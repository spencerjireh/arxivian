// Feed: the feed's controls in the dock (sort, Filters popover, search). The search field
// opens above the pill and stays there while a query is set.
import { useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { ArrowUpDown, Search, SlidersHorizontal, X } from 'lucide-react'
import Dock, { DockDivider } from '@/components/layout/Dock'
import Chip from '@/components/ui/Chip'
import Popover from '@/components/ui/Popover'
import { dockItemClass, selectClass } from '@/lib/formClasses'
import FeedFilters from './FeedFilters'
import type { FeedSort, FeedView } from '../lib/feedView'

interface FeedDockProps {
  view: FeedView
  onViewChange: (patch: Partial<FeedView>) => void
  /** The search draft: filters as you type, while the URL write is debounced by the page. */
  query: string
  onQueryChange: (query: string) => void
  categories: string[]
  showDismissed: boolean
  includeDismissed: boolean
  onDismissedChange: (next: boolean) => void
  onClear: () => void
  filterCount: number
}

const SORTS: { value: FeedSort; label: string }[] = [
  { value: 'ranked', label: 'Ranked' },
  { value: 'newest', label: 'Newest' },
]

/**
 * From `sm` up both sort options show; on phones one button names the current sort and
 * switches to the other, and Filters keeps only its icon, so the pill fits a 375px screen.
 */
export default function FeedDock({
  view,
  onViewChange,
  query,
  onQueryChange,
  categories,
  showDismissed,
  includeDismissed,
  onDismissedChange,
  onClear,
  filterCount,
}: FeedDockProps) {
  const [searchOpen, setSearchOpen] = useState(false)
  const inputRef = useRef<HTMLInputElement>(null)
  const searching = searchOpen || query !== ''
  useEffect(() => {
    if (searchOpen) inputRef.current?.focus()
  }, [searchOpen])

  const current = SORTS.find((s) => s.value === view.sort) ?? SORTS[0]
  const other = SORTS.find((s) => s.value !== current.value) ?? SORTS[1]

  return (
    <Dock
      above={
        searching && (
          <input
            ref={inputRef}
            type="search"
            aria-label="Search this week"
            placeholder="Search this week"
            value={query}
            onChange={(e) => onQueryChange(e.target.value)}
            className={clsx(selectClass, 'pointer-events-auto w-full max-w-sm shadow-lg')}
          />
        )
      }
    >
      <div role="group" aria-label="Sort" className="hidden gap-1 sm:flex">
        {SORTS.map(({ value, label }) => {
          const active = view.sort === value
          return (
            <button
              key={value}
              type="button"
              aria-pressed={active}
              onClick={() => onViewChange({ sort: value })}
              className={dockItemClass(active ? 'on' : 'idle')}
            >
              {label}
            </button>
          )
        })}
      </div>
      <button
        type="button"
        aria-label={`Sorted ${current.label.toLowerCase()}, switch to ${other.label.toLowerCase()}`}
        onClick={() => onViewChange({ sort: other.value })}
        className={clsx(dockItemClass(), 'sm:hidden')}
      >
        <ArrowUpDown className="h-4 w-4" strokeWidth={1.5} />
        {current.label}
      </button>

      <Popover
        label="Filters"
        placement="above"
        triggerProps={{
          variant: 'ghost',
          size: 'md',
          className: 'rounded-full px-3 font-normal',
          leftIcon: <SlidersHorizontal className="h-4 w-4" strokeWidth={1.5} />,
        }}
        trigger={
          <>
            <span className="sr-only sm:not-sr-only">Filters</span>{' '}
            {filterCount > 0 && <Chip size="sm">{filterCount}</Chip>}
          </>
        }
      >
        <FeedFilters
          view={view}
          categories={categories}
          showDismissed={showDismissed}
          includeDismissed={includeDismissed}
          onChange={onViewChange}
          onDismissedChange={onDismissedChange}
          onClear={onClear}
          filterCount={filterCount}
        />
      </Popover>

      <DockDivider />
      <button
        type="button"
        aria-label={searching ? 'Close search' : 'Search'}
        aria-expanded={searching}
        onClick={() => {
          if (searching) onQueryChange('')
          setSearchOpen(!searching)
        }}
        className={dockItemClass(searching ? 'on' : 'idle')}
      >
        {searching ? (
          <X className="h-4 w-4" strokeWidth={1.5} />
        ) : (
          <Search className="h-4 w-4" strokeWidth={1.5} />
        )}
      </button>
    </Dock>
  )
}
