import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { HttpResponse, http } from 'msw'
import { vi } from 'vitest'
import type { Job, OutreachRecipient } from '../types'
import { server } from '../test/server'
import { OutreachPanel } from './OutreachPanel'

const job = {
  url: 'https://example.com/jobs/1', applied: true,
} as Job

const recipient: OutreachRecipient = {
  id: 'recipient-1', first_name: 'Morgan', last_name: 'Manager',
  email: 'morgan@example.com', title: 'Engineering Manager', status: 'suppressed',
  subject: 'Platform Engineer application', body_text: 'Hello Morgan',
}

function renderPanel() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <OutreachPanel job={job} />
    </QueryClientProvider>,
  )
}

describe('OutreachPanel', () => {
  it('saves unfinished text when leaving immediately and reloads it on return', async () => {
    let saved = { ...recipient, status: 'ready' }
    const requests: unknown[] = []
    server.use(
      http.get('/api/outreach', () => HttpResponse.json({
        batch: { id: 'batch-1', status: 'ready_for_review', recipients: [saved] },
      })),
      http.post('/api/outreach/draft', async ({ request }) => {
        const edit = await request.json() as { subject: string; body_text: string }
        requests.push(edit)
        saved = { ...saved, subject: edit.subject, body_text: edit.body_text }
        return HttpResponse.json({ updated: true })
      }),
    )
    const panel = renderPanel()
    fireEvent.change(await screen.findByLabelText('Subject'), { target: { value: '' } })
    fireEvent.change(screen.getByLabelText('Message'), { target: { value: 'One\nTwo  ' } })
    panel.unmount()
    await waitFor(() => expect(requests).toEqual([{ recipient_id: recipient.id, subject: '', body_text: 'One\nTwo  ' }]))
    renderPanel()
    expect(await screen.findByLabelText('Subject')).toHaveValue('')
    expect(screen.getByLabelText('Message')).toHaveValue('One\nTwo  ')
  })

  it('keeps newer edits through an earlier save and retries a failed save', async () => {
    let release!: () => void
    const wait = new Promise<void>((resolve) => { release = resolve })
    const bodies: string[] = []
    server.use(
      http.get('/api/outreach', () => HttpResponse.json({
        batch: { id: 'batch-1', status: 'ready_for_review', recipients: [{ ...recipient, status: 'ready' }] },
      })),
      http.post('/api/outreach/draft', async ({ request }) => {
        bodies.push((await request.json() as { body_text: string }).body_text)
        if (bodies.length === 1) await wait
        else if (bodies.length === 2) return HttpResponse.json({ error: 'Try again' }, { status: 500 })
        return HttpResponse.json({ updated: true })
      }),
    )
    renderPanel()
    const message = await screen.findByLabelText('Message')
    await userEvent.click(screen.getByRole('checkbox'))
    fireEvent.change(message, { target: { value: 'First' } })
    await waitFor(() => expect(bodies).toEqual(['First']))
    fireEvent.change(message, { target: { value: 'Second' } })
    release()
    await userEvent.click(await screen.findByRole('button', { name: 'Retry save' }))
    await waitFor(() => expect(bodies).toEqual(['First', 'Second', 'Second']))
    await waitFor(() => expect(screen.queryByText('Saving edits…')).not.toBeInTheDocument())
    expect(message).toHaveValue('Second')
    expect(screen.getByRole('checkbox')).not.toBeChecked()
  })

  it('saves a follow-up without exporting or sending it', async () => {
    let saved: unknown
    server.use(
      http.get('/api/outreach', () => HttpResponse.json({
        batch: { id: 'batch-1', status: 'drafted', recipients: [{
          ...recipient, status: 'drafted', followup: { status: 'ready', body_text: 'Original' },
        }] },
      })),
      http.post('/api/outreach/draft', async ({ request }) => {
        saved = await request.json()
        return HttpResponse.json({ updated: true })
      }),
    )
    renderPanel()
    await userEvent.click(await screen.findByText('Review follow-up'))
    fireEvent.change(screen.getByLabelText('Follow-up message'), { target: { value: 'Checking in' } })
    await waitFor(() => expect(saved).toEqual({ recipient_id: recipient.id, followup: true, body_text: 'Checking in' }))
  })

  it('starts Apollo preparation only after the user confirms the manual action', async () => {
    let prepareRequest: Record<string, unknown> | undefined
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    server.use(
      http.get('/api/outreach', () => HttpResponse.json({ error: 'Not found' }, { status: 404 })),
      http.post('/api/outreach/prepare', async ({ request }) => {
        prepareRequest = await request.json() as Record<string, unknown>
        return HttpResponse.json({ batch: { id: 'batch-1', status: 'queued' } }, { status: 202 })
      }),
    )
    renderPanel()

    await userEvent.click(await screen.findByRole('button', { name: 'Prepare outreach emails' }))

    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('Apollo enrichment credits'))
    expect(prepareRequest).toEqual({ job_url: job.url })
    confirm.mockRestore()
  })

  it('lets a user undo never contact', async () => {
    let status = 'suppressed'
    let requestedRecipient = ''
    server.use(
      http.get('/api/outreach', () => HttpResponse.json({
        batch: { id: 'batch-1', status: status === 'suppressed' ? 'completed' : 'ready_for_review', recipients: [{ ...recipient, status }] },
        gmail_account: 'me@example.com',
      })),
      http.post('/api/outreach/restore-suppressed', async ({ request }) => {
        const body = await request.json() as { recipient_id: string }
        requestedRecipient = body.recipient_id
        status = 'needs_edit'
        return HttpResponse.json({ batch: { id: 'batch-1', status: 'ready_for_review', recipients: [{ ...recipient, status }] } })
      }),
    )
    renderPanel()

    await userEvent.click(await screen.findByRole('button', { name: 'Undo never contact' }))

    expect(requestedRecipient).toBe('recipient-1')
    expect(await screen.findByRole('button', { name: 'Never contact' })).toBeInTheDocument()
  })

  it('offers Gmail drafts and direct delivery from the Send menu', async () => {
    let approved: Record<string, unknown> | undefined
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    server.use(
      http.get('/api/outreach', () => HttpResponse.json({
        batch: { id: 'batch-1', status: 'ready_for_review', recipients: [{ ...recipient, status: 'ready' }] },
        gmail_account: 'me@example.com',
      })),
      http.post('/api/outreach/approve', async ({ request }) => {
        approved = await request.json() as Record<string, unknown>
        return HttpResponse.json({ batch: { id: 'batch-1', status: 'scheduled', recipients: [] } })
      }),
    )
    renderPanel()

    await userEvent.click(await screen.findByText('Send', { selector: 'summary' }))
    expect(screen.getByRole('menuitem', { name: /Create Gmail drafts/ })).toBeInTheDocument()
    await userEvent.click(screen.getByRole('menuitem', { name: /Send directly/ }))

    expect(approved).toMatchObject({ batch_id: 'batch-1', confirmed: true })
    expect(approved?.recipients).toEqual([{
      id: 'recipient-1', subject: 'Platform Engineer application', body_text: 'Hello Morgan',
    }])
    confirm.mockRestore()
  })

  it('opens the Send menu above when there is not enough room below', async () => {
    const animationFrame = vi.spyOn(window, 'requestAnimationFrame')
      .mockImplementation((callback) => { callback(0); return 0 })
    server.use(
      http.get('/api/outreach', () => HttpResponse.json({
        batch: { id: 'batch-1', status: 'ready_for_review', recipients: [{ ...recipient, status: 'ready' }] },
        gmail_account: 'me@example.com',
      })),
    )
    renderPanel()

    const send = await screen.findByText('Send', { selector: 'summary' })
    vi.spyOn(send, 'getBoundingClientRect').mockReturnValue({
      top: 700, bottom: 736, left: 0, right: 90, width: 90, height: 36, x: 0, y: 700, toJSON: () => ({}),
    })
    const menu = send.parentElement?.querySelector<HTMLElement>('.action-menu-popover')
    vi.spyOn(menu!, 'getBoundingClientRect').mockReturnValue({
      top: 0, bottom: 150, left: 0, right: 280, width: 280, height: 150, x: 0, y: 0, toJSON: () => ({}),
    })

    await userEvent.click(send)

    expect(await screen.findByText('Create Gmail drafts')).toBeVisible()
    await vi.waitFor(() => expect(send.parentElement).toHaveClass('open-above'))
    animationFrame.mockRestore()
  })

  it('adds optional feedback when redrafting emails', async () => {
    let redraftRequest: Record<string, unknown> | undefined
    let finishRedraft!: () => void
    const redraftPending = new Promise<void>((resolve) => { finishRedraft = resolve })
    server.use(
      http.get('/api/outreach', () => HttpResponse.json({
        batch: { id: 'batch-1', status: 'ready_for_review', recipients: [{ ...recipient, status: 'ready' }] },
        gmail_account: 'me@example.com',
      })),
      http.post('/api/outreach/redraft', async ({ request }) => {
        redraftRequest = await request.json() as Record<string, unknown>
        await redraftPending
        return HttpResponse.json({ batch: { id: 'batch-1', status: 'ready_for_review', recipients: [{ ...recipient, status: 'ready' }] } })
      }),
    )
    renderPanel()

    await userEvent.click(await screen.findByRole('button', { name: 'Redraft emails' }))
    const dialog = screen.getByRole('dialog', { name: 'Redraft emails' })
    await userEvent.type(within(dialog).getByLabelText(/Feedback/), 'Make the opening more direct.')
    await userEvent.click(within(dialog).getByRole('button', { name: 'Redraft emails' }))

    expect(screen.queryByRole('dialog', { name: 'Redraft emails' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Redrafting…' })).toBeDisabled()
    expect(screen.getByText('Send', { selector: 'summary' })).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByRole('button', { name: 'Cancel batch' })).toBeDisabled()
    expect(redraftRequest).toEqual({
      batch_id: 'batch-1', feedback: 'Make the opening more direct.',
    })

    finishRedraft()
    expect(await screen.findByText('Emails redrafted.')).toBeInTheDocument()
  })
})
