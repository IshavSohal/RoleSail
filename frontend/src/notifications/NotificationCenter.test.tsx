import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { HttpResponse, http } from 'msw'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, vi } from 'vitest'
import { App } from '../App'
import { server } from '../test/server'
import type { DashboardNotification, Job, OutreachFollowup, TailoringStatus } from '../types'

const account = 'me@gmail.com'
const sent = '2026-11-27T17:00:00+00:00'
const due = '2026-11-29T17:00:00+00:00'
const jobUrl = 'https://example.com/jobs/1?a=one&b=two'
const job = {
  url: jobUrl, title: 'Platform Engineer', company: 'Example', applied: true,
  applied_tab: 'drafts_done', status: 'Drafts created', application_url: jobUrl,
  outreach_summary: { followups_ready: 1 },
} as Job
const outreachBase = {
  job_url: jobUrl, job_title: job.title, company: job.company, applied_tab: 'drafts_done', created_at: due,
} as const
const drafts: DashboardNotification = {
  ...outreachBase, id: `outreach_drafts:${jobUrl}`, kind: 'outreach_drafts', recipient_id: 'alex', count: 2, needs_edit: 1,
}
const followups: DashboardNotification = {
  ...outreachBase, id: `followups:${jobUrl}`, kind: 'followups', recipient_id: 'pat', count: 1, needs_edit: 0,
}
const tailored: DashboardNotification = {
  id: 'tailored:2026-11-29T18:00:00+00:00', kind: 'tailored', job_url: 'https://example.com/jobs/2',
  job_title: 'Data Engineer', company: 'Acme', count: 1, created_at: '2026-11-29T18:00:00+00:00',
}
const idleTailoring: TailoringStatus = { status: 'idle', current: null, queued: [], recent: [] }

function useDashboardServer(notifications: () => DashboardNotification[], tailoring: () => TailoringStatus = () => idleTailoring) {
  server.use(
    http.get('/api/usage/summary', () => HttpResponse.json({})),
    http.get('/api/jobs', () => HttpResponse.json({ jobs: [job] })),
    http.get('/api/tailoring/status', () => HttpResponse.json(tailoring())),
    http.get('/api/discovery/status', () => HttpResponse.json({ status: 'idle' })),
    http.get('/api/pipeline/status', () => HttpResponse.json({ run: null })),
    http.get('/api/notifications', () => HttpResponse.json({ items: notifications() })),
  )
}

function renderApp() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/']}><App /></MemoryRouter></QueryClientProvider>)
}

beforeEach(() => localStorage.setItem('rolesailTheme', 'light'))
afterEach(() => localStorage.clear())

it('groups notifications under the bell, dismisses tailoring, and opens a follow-up for review', async () => {
  let followup: OutreachFollowup = {
    gmail_account_email: account, status: 'ready', thread_id: 'gmail-thread',
    original_sent_at: sent, due_at: due, body_text: 'Suggested follow-up',
    exported_at: null, sent_at: null, replied_at: null, error: null,
  }
  let reviewRequest: object | undefined
  useDashboardServer(() => [tailored, ...(followup.status === 'ready' ? [followups] : []), drafts])
  server.use(
    http.get('/api/outreach', () => HttpResponse.json({
      gmail_followup_account: account,
      batch: {
        id: 'batch', status: 'drafted',
        recipients: [{ id: 'pat', first_name: 'Pat', email: 'pat@example.com', status: 'drafted', followup }],
      },
    })),
    http.post('/api/outreach/follow-up', async ({ request }) => {
      reviewRequest = await request.json() as object
      followup = { ...followup, status: 'sent', sent_at: due }
      return HttpResponse.json({ updated: true })
    }),
  )
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
  try {
    renderApp()
    expect(screen.queryByRole('link', { name: 'Notifications' })).not.toBeInTheDocument()
    await userEvent.click(await screen.findByRole('button', { name: 'Notifications, 3 new' }))
    const menu = screen.getByRole('region', { name: 'Notifications' })
    expect(within(menu).getAllByRole('listitem')).toHaveLength(3)
    expect(within(menu).getByRole('link', { name: /Outreach drafts ready/ }))
      .toHaveTextContent('2 drafts for Platform Engineer at Example · 1 needs editing')

    await userEvent.click(within(menu).getByRole('button', { name: 'Dismiss Resume tailored' }))
    expect(screen.getByRole('button', { name: 'Notifications, 2 new' })).toBeInTheDocument()
    expect(JSON.parse(localStorage.getItem('rolesailDismissedNotifications') ?? '[]')).toEqual([tailored.id])

    await userEvent.click(within(menu).getByRole('link', { name: /Follow-ups ready/ }))
    expect(screen.queryByRole('region', { name: 'Notifications' })).not.toBeInTheDocument()
    const textarea = await screen.findByLabelText('Follow-up message')
    expect(screen.getByRole('link', { name: 'Open in Gmail' })).toHaveAttribute('href', expect.stringContaining('#all/gmail-thread'))
    await userEvent.clear(textarea)
    await userEvent.type(textarea, 'My reviewed message')
    await userEvent.click(screen.getByRole('button', { name: 'Send now' }))
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('pat@example.com'))
    expect(reviewRequest).toEqual({
      recipient_id: 'pat', action: 'send', body_text: 'My reviewed message', confirmed_account: account, confirmed: true,
    })
    expect(await screen.findByRole('button', { name: 'Notifications, 1 new' })).toBeInTheDocument()
  } finally {
    confirm.mockRestore()
  }
})

it('pops up a toast only for notifications that arrive after the dashboard loads', async () => {
  let finished = false
  const request = { id: 'request-1', kind: 'job', target_url: tailored.job_url } as const
  useDashboardServer(
    () => finished ? [tailored, drafts] : [drafts],
    () => finished
      ? { ...idleTailoring, recent: [{ ...request, status: 'complete' }] }
      : { ...idleTailoring, status: 'running', current: { ...request, status: 'running' } },
  )
  renderApp()
  const toasts = screen.getByRole('region', { name: 'New notifications' })
  expect(await screen.findByRole('button', { name: 'Notifications, 1 new' })).toBeInTheDocument()
  expect(within(toasts).queryByRole('link')).not.toBeInTheDocument()

  finished = true
  const toast = await within(toasts).findByRole('link', { name: /Resume tailored/ }, { timeout: 4_000 })
  expect(toast).toHaveTextContent('Data Engineer at Acme')
  expect(within(toasts).getAllByRole('link')).toHaveLength(1)
  expect(screen.getByRole('button', { name: 'Notifications, 2 new' })).toBeInTheDocument()

  await userEvent.click(within(toasts).getByRole('button', { name: 'Close notification' }))
  expect(within(toasts).queryByRole('link')).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Notifications, 2 new' })).toBeInTheDocument()
})
