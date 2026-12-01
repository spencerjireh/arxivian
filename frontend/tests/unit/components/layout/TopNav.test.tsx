import { screen, fireEvent } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import TopNav from '@/components/layout/TopNav'
import { renderWithProviders } from '../../../helpers/renderWithProviders'
import { mockSession, resetSession } from '../../../mocks/auth'

vi.mock('@/lib/auth', () => import('../../../mocks/auth'))

function renderNav(path = '/') {
  return renderWithProviders(
    <Routes>
      <Route path="*" element={<TopNav />} />
    </Routes>,
    { initialEntries: [path] }
  )
}

function linkNames() {
  return screen.getAllByRole('link').map((l) => l.textContent?.trim())
}

beforeEach(() => {
  resetSession()
})

describe('TopNav', () => {
  it('shows the same links on every page, with a sign-in link when signed out', () => {
    const { unmount } = renderNav('/papers/2401.00001')
    expect(linkNames()).toEqual(['Arxivian', 'About', 'Pricing', 'Sign in'])
    expect(screen.getByRole('link', { name: 'Arxivian' })).toHaveAttribute('href', '/')
    expect(screen.getByRole('link', { name: 'Sign in' })).toHaveAttribute('href', '/sign-in')
    expect(screen.queryByRole('button', { name: 'Account menu' })).not.toBeInTheDocument()
    unmount()
    renderNav('/about')
    expect(linkNames()).toEqual(['Arxivian', 'About', 'Pricing', 'Sign in'])
    expect(screen.getByRole('link', { name: 'About' })).toHaveAttribute('aria-current', 'page')
    expect(screen.getByRole('link', { name: 'Pricing' })).not.toHaveAttribute('aria-current')
  })

  it('swaps Sign in for an account menu holding Library, Settings and Sign out', async () => {
    mockSession.isSignedIn = true
    renderNav('/settings')
    expect(linkNames()).toEqual(['Arxivian', 'About', 'Pricing'])

    fireEvent.click(screen.getByRole('button', { name: 'Account menu' }))
    expect(screen.getByText('Test User')).toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: 'Library' })).toHaveAttribute('href', '/library')
    expect(screen.getByRole('menuitem', { name: 'Settings' })).toHaveAttribute('href', '/settings')
    fireEvent.click(screen.getByRole('menuitem', { name: /Sign out/ }))
    await vi.waitFor(() => expect(mockSession.signOut).toHaveBeenCalledTimes(1))
  })
})
