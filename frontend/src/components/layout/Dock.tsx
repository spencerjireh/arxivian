// App shell: the floating dock at the foot of the app pages (feed, paper, library,
// settings). Feed and Library first, then the controls of the page that renders it. It is
// the one thing that stays in reach while the letterhead scrolls away.
import { Link, useLocation } from 'react-router-dom'
import { useSession } from '@/lib/auth'
import { dockItemClass } from '@/lib/formClasses'

interface DockProps {
  /** The page's own controls, set after the navigation links. */
  children?: React.ReactNode
  /** Rendered just above the pill (the feed's search field). */
  above?: React.ReactNode
}

export function DockDivider() {
  return <span aria-hidden="true" className="mx-1 h-5 w-px shrink-0 bg-stone-200" />
}

export default function Dock({ children, above }: DockProps) {
  const { isSignedIn } = useSession()
  const { pathname } = useLocation()
  const links = [
    { to: '/', label: 'Feed' },
    ...(isSignedIn ? [{ to: '/library', label: 'Library' }] : []),
  ]

  return (
    <div
      data-dock
      className="pointer-events-none fixed inset-x-0 bottom-4 z-40 flex flex-col items-center gap-2 px-3"
    >
      {above}
      {/* `relative`: on phones a Popover panel inside spans the pill. */}
      <nav
        aria-label="Dock"
        className="pointer-events-auto relative flex max-w-full items-center gap-1 rounded-full border border-stone-200 bg-white p-1.5 shadow-lg"
      >
        {links.map(({ to, label }) => {
          const current = pathname === to
          return (
            <Link
              key={to}
              to={to}
              aria-current={current ? 'page' : undefined}
              className={dockItemClass(current ? 'current' : 'idle')}
            >
              {label}
            </Link>
          )
        })}
        {children && (
          <>
            <DockDivider />
            {children}
          </>
        )}
      </nav>
    </div>
  )
}
