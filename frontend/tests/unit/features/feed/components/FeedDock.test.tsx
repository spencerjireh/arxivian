import { screen, fireEvent, within } from '@testing-library/react'
import FeedDock from '@/features/feed/components/FeedDock'
import { EMPTY_VIEW } from '@/features/feed/lib/feedView'
import { renderWithProviders } from '../../../../helpers/renderWithProviders'
import { mockSession, resetSession } from '../../../../mocks/auth'

vi.mock('@/lib/auth', () => import('../../../../mocks/auth'))

function mount(props: Partial<React.ComponentProps<typeof FeedDock>> = {}) {
  const handlers = {
    onViewChange: vi.fn(),
    onQueryChange: vi.fn(),
    onDismissedChange: vi.fn(),
    onClear: vi.fn(),
  }
  renderWithProviders(
    <FeedDock
      view={EMPTY_VIEW}
      query=""
      categories={['cs.LG']}
      showDismissed
      includeDismissed={false}
      filterCount={0}
      {...handlers}
      {...props}
    />
  )
  return handlers
}

beforeEach(() => {
  resetSession()
})

describe('FeedDock', () => {
  it('leads with Feed as the current page and adds Library only when signed in', () => {
    mount()
    const dock = screen.getByRole('navigation', { name: 'Dock' })
    expect(within(dock).getByRole('link', { name: 'Feed' })).toHaveAttribute('aria-current', 'page')
    expect(within(dock).queryByRole('link', { name: 'Library' })).not.toBeInTheDocument()
  })

  it('links to the library for a signed-in reader', () => {
    mockSession.isSignedIn = true
    mount()
    expect(screen.getByRole('link', { name: 'Library' })).toHaveAttribute('href', '/library')
  })

  it('switches the sort and marks the active one', () => {
    const { onViewChange } = mount({ view: { ...EMPTY_VIEW, sort: 'newest' } })
    const group = screen.getByRole('group', { name: 'Sort' })
    expect(within(group).getByRole('button', { name: 'Newest' })).toHaveAttribute(
      'aria-pressed',
      'true'
    )
    fireEvent.click(within(group).getByRole('button', { name: 'Ranked' }))
    expect(onViewChange).toHaveBeenCalledWith({ sort: 'ranked' })
    // The phone control names the current sort and switches to the other one.
    fireEvent.click(screen.getByRole('button', { name: 'Sorted newest, switch to ranked' }))
    expect(onViewChange).toHaveBeenLastCalledWith({ sort: 'ranked' })
  })

  it('opens the search field on demand, focuses it and reports typing', () => {
    const { onQueryChange } = mount()
    expect(screen.queryByRole('searchbox')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Search' }))
    const input = screen.getByRole('searchbox', { name: 'Search this week' })
    expect(input).toHaveFocus()
    fireEvent.change(input, { target: { value: 'attention' } })
    expect(onQueryChange).toHaveBeenCalledWith('attention')
  })

  it('keeps the field open while a query is set, and closing clears it', () => {
    const { onQueryChange } = mount({ query: 'attention' })
    expect(screen.getByRole('searchbox')).toHaveValue('attention')
    fireEvent.click(screen.getByRole('button', { name: 'Close search' }))
    expect(onQueryChange).toHaveBeenCalledWith('')
  })

  it('opens the Filters dialog from a badge-counted trigger and wires its controls', () => {
    const { onViewChange, onClear } = mount({ filterCount: 2 })
    const trigger = screen.getByRole('button', { name: 'Filters 2' })
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(trigger)
    const dialog = screen.getByRole('dialog', { name: 'Filters' })
    fireEvent.click(within(dialog).getByLabelText('cs.LG'))
    expect(onViewChange).toHaveBeenCalledWith({ categories: ['cs.LG'] })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Clear filters' }))
    expect(onClear).toHaveBeenCalledTimes(1)
  })

  it('shows no badge without filters', () => {
    mount()
    expect(screen.getByRole('button', { name: 'Filters' })).toBeInTheDocument()
  })
})
