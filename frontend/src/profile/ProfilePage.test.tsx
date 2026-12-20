import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { HttpResponse, http } from 'msw'
import { Link, RouterProvider, createMemoryRouter } from 'react-router-dom'
import { vi } from 'vitest'
import { server } from '../test/server'
import { ProfilePage } from './ProfilePage'

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createMemoryRouter([
    { path: '/profile', element: <><Link to="/">Job inbox</Link><ProfilePage /></> },
    { path: '/', element: <h1>Inbox page</h1> },
  ], { initialEntries: ['/profile'] })
  return render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )
}

function serveSettings() {
  server.use(http.get('/api/settings', () => HttpResponse.json({
    profile: { outreach: { writing_samples: ['First sample'] } },
    searches: { boards: ['indeed'] },
    password_configured: false,
  })))
}

describe('ProfilePage', () => {
  afterEach(() => vi.restoreAllMocks())

  it('keeps blank lines typed into sample fields and saves them inside the sample', async () => {
    let savedProfile: Record<string, unknown> | undefined
    serveSettings()
    server.use(http.put('/api/settings/profile', async ({ request }) => {
      savedProfile = (await request.json() as { profile: Record<string, unknown> }).profile
      return HttpResponse.json({})
    }))
    renderPage()

    expect(await screen.findByLabelText(/Writing samples, used for how you introduce yourself/)).toHaveValue('First sample')
    const emailSamples = screen.getByLabelText(/Email samples/)
    await userEvent.type(emailSamples, 'Hi Sam,{Enter}{Enter}Thanks{Enter}---{Enter}Second')

    expect(emailSamples).toHaveValue('Hi Sam,\n\nThanks\n---\nSecond')
    await userEvent.click(screen.getByRole('button', { name: 'Save profile' }))
    await screen.findByText('Profile saved.')
    expect(savedProfile?.outreach).toMatchObject({ email_samples: ['Hi Sam,\n\nThanks', 'Second'] })
  })

  it('asks before leaving with unsaved changes and stays when the user cancels', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    serveSettings()
    renderPage()

    await userEvent.type(await screen.findByLabelText(/Email samples/), 'Draft')
    await userEvent.click(screen.getByRole('link', { name: 'Job inbox' }))

    expect(confirm).toHaveBeenCalledWith('You have unsaved changes. Leave this page and discard them?')
    expect(screen.getByLabelText(/Email samples/)).toHaveValue('Draft')

    confirm.mockReturnValue(true)
    await userEvent.click(screen.getByRole('link', { name: 'Job inbox' }))
    expect(await screen.findByRole('heading', { name: 'Inbox page' })).toBeInTheDocument()
  })

  it('leaves without asking when nothing changed', async () => {
    const confirm = vi.spyOn(window, 'confirm')
    serveSettings()
    renderPage()

    await screen.findByLabelText(/Email samples/)
    await userEvent.click(screen.getByRole('link', { name: 'Job inbox' }))

    expect(await screen.findByRole('heading', { name: 'Inbox page' })).toBeInTheDocument()
    expect(confirm).not.toHaveBeenCalled()
  })

  it('still warns about profile edits after saving job preferences', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    serveSettings()
    server.use(http.put('/api/settings/searches', () => HttpResponse.json({})))
    renderPage()

    await userEvent.type(await screen.findByLabelText(/Email samples/), 'Draft')
    await userEvent.click(screen.getByRole('button', { name: 'Job preferences' }))
    await userEvent.type(screen.getByLabelText(/^Boards/), '{Enter}linkedin')
    await userEvent.click(screen.getByRole('button', { name: 'Save preferences' }))
    await screen.findByText('Job preferences saved.')
    await userEvent.click(screen.getByRole('link', { name: 'Job inbox' }))

    expect(confirm).toHaveBeenCalled()
    await userEvent.click(screen.getByRole('button', { name: 'Personal profile' }))
    expect(screen.getByLabelText(/Email samples/)).toHaveValue('Draft')
  })
})
