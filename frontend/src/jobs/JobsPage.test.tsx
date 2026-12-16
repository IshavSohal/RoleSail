import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { HttpResponse, http } from 'msw'
import { MemoryRouter } from 'react-router-dom'
import type { Job } from '../types'
import { server } from '../test/server'
import { JobsPage } from './JobsPage'

const baseJob: Job = {
  url: 'https://example.com/jobs/1', title: 'Platform Engineer', company: 'Example',
  company_logo: '', location: 'Toronto', site: 'Example', strategy: '', salary: '',
  posted_at: '2026-09-19', posted_label: 'Posted Sep 19, 2026', score: 9,
  reasoning: 'Strong match', description: 'Responsibilities\nBuild systems', detail_error: '',
  application_url: 'https://example.com/jobs/1/apply', applied: false, applied_at: '',
  applied_label: '', applied_tab: 'active', status: 'Scored', priority: false,
  has_tailored: false, has_pdf: false, has_tex: false, has_report: false,
  can_tailor: true, can_retailor: false, tailor_attempts: 0, outreach_summary: null,
}

function renderPage(jobs: Job[]) {
  server.use(
    http.get('/api/jobs', () => HttpResponse.json({ jobs })),
    http.get('/api/tailoring/status', () => HttpResponse.json({ status: 'idle', current: null, queued: [], recent: [] })),
    http.get('/api/discovery/status', () => HttpResponse.json({ status: 'idle' })),
    http.get('/api/pipeline/status', () => HttpResponse.json({ run: null })),
  )
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}><MemoryRouter><JobsPage /></MemoryRouter></QueryClientProvider>)
}

describe('JobsPage', () => {
  it('filters between the active and tailored buckets without a reload', async () => {
    const tailored = { ...baseJob, url: 'https://example.com/jobs/2', title: 'Frontend Engineer', status: 'Tailored', has_tailored: true, has_pdf: true, can_tailor: false, can_retailor: true }
    renderPage([baseJob, tailored])
    expect((await screen.findAllByText('Platform Engineer')).length).toBeGreaterThan(0)
    expect(screen.queryByText('Frontend Engineer')).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Tailored (1)' }))
    expect((await screen.findAllByText('Frontend Engineer')).length).toBeGreaterThan(0)
    expect(screen.queryByText('Platform Engineer')).not.toBeInTheDocument()
  })

  it('shows a drafts-ready pill on needs-drafts jobs that already have outreach drafts', async () => {
    const waiting = {
      ...baseJob,
      url: 'https://example.com/jobs/waiting',
      title: 'Waiting Role',
      applied: true,
      applied_at: '2026-10-01T12:00:00+00:00',
      applied_tab: 'needs_drafts' as const,
      status: 'Needs drafts',
    }
    const ready = {
      ...waiting,
      url: 'https://example.com/jobs/ready',
      title: 'Ready Role',
      outreach_summary: {
        batch_id: 'batch-1',
        status: 'ready_for_review',
        ready: 2,
        sent: 0,
        failed: 0,
        review_required: true,
      },
    }
    renderPage([waiting, ready])
    await userEvent.click(await screen.findByRole('button', { name: 'Needs drafts (2)' }))
    expect(within(screen.getByRole('button', { name: /Ready Role/ })).getByText('Drafts ready')).toBeInTheDocument()
    expect(within(screen.getByRole('button', { name: /Waiting Role/ })).queryByText('Drafts ready')).not.toBeInTheDocument()
  })

  it('moves a needs-drafts job to Done', async () => {
    const waiting = {
      ...baseJob,
      applied: true,
      applied_at: '2026-10-01T12:00:00+00:00',
      applied_tab: 'needs_drafts' as const,
      status: 'Needs drafts',
    }
    let jobs: Job[] = [waiting]
    const requests: unknown[] = []
    renderPage(jobs)
    server.use(
      http.get('/api/jobs', () => HttpResponse.json({ jobs })),
      http.get('/api/notifications', () => HttpResponse.json({ items: [] })),
      http.post('/api/jobs/done', async ({ request }) => {
        requests.push(await request.json())
        jobs = [{ ...waiting, applied_tab: 'drafts_done', status: 'Marked done' }]
        return HttpResponse.json({ updated: true, applied_tab: 'drafts_done' })
      }),
    )

    await userEvent.click(await screen.findByRole('button', { name: 'Needs drafts (1)' }))
    await userEvent.click(await screen.findByRole('button', { name: 'Move to Done' }))

    expect(await screen.findByRole('button', { name: 'Done (1)' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Needs drafts (0)' })).toBeInTheDocument()
    expect(requests).toEqual([{ url: waiting.url }])
  })

  it('searches the current bucket and reports empty results', async () => {
    renderPage([baseJob])
    const search = await screen.findByRole('searchbox', { name: 'Search jobs' })
    await userEvent.type(search, 'missing role')
    expect(screen.getByText('No jobs match this view.')).toBeInTheDocument()
  })

  it('selects all companies by default and allows individual companies to be excluded', async () => {
    const secondJob = { ...baseJob, url: 'https://example.com/jobs/2', title: 'Product Engineer', company: 'Acme' }
    renderPage([baseJob, secondJob])

    await userEvent.click(await screen.findByText('Companies · All'))
    expect(screen.getByRole('checkbox', { name: /Acme/ })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: /Example/ })).toBeChecked()

    await userEvent.click(screen.getByRole('checkbox', { name: /Acme/ }))
    expect(screen.queryByText('Product Engineer')).not.toBeInTheDocument()
    expect((screen.getAllByText('Platform Engineer')).length).toBeGreaterThan(0)

    await userEvent.click(screen.getByRole('button', { name: 'Select all' }))
    expect((screen.getAllByText('Product Engineer')).length).toBeGreaterThan(0)

    await userEvent.click(screen.getByRole('button', { name: 'Clear' }))
    expect(screen.getByText('No jobs match this view.')).toBeInTheDocument()
  })

  it('keeps company selections separate for each status tab', async () => {
    const secondJob = { ...baseJob, url: 'https://example.com/jobs/2', title: 'Product Engineer', company: 'Acme' }
    const tailored = { ...baseJob, url: 'https://example.com/jobs/3', title: 'Frontend Engineer', company: 'Contoso', status: 'Tailored', has_tailored: true, has_pdf: true, can_tailor: false, can_retailor: true }
    renderPage([baseJob, secondJob, tailored])

    await userEvent.click(await screen.findByText('Companies · All'))
    await userEvent.click(screen.getByRole('checkbox', { name: /Acme/ }))
    await userEvent.click(screen.getByRole('button', { name: 'Tailored (1)' }))

    expect(screen.getByRole('checkbox', { name: /Contoso/ })).toBeChecked()
    expect(screen.getAllByText('Frontend Engineer').length).toBeGreaterThan(0)

    await userEvent.click(screen.getByRole('checkbox', { name: /Contoso/ }))
    expect(screen.getByText('No jobs match this view.')).toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: 'Jobs (2)' }))
    expect(screen.getByRole('checkbox', { name: /Acme/ })).not.toBeChecked()
    expect(screen.getByRole('checkbox', { name: /Example/ })).toBeChecked()
    expect(screen.queryByText('Product Engineer')).not.toBeInTheDocument()
  })
})
