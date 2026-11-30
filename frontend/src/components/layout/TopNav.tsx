// App shell: the letterhead every page opens with, set in the feed column rather than a
// full-width bar (Feed, About, Pricing; Library, Settings and the account menu when signed
// in; Sign in otherwise). It scrolls away with the page.
import { Link, useLocation } from 'react-router-dom'
import clsx from 'clsx'
import { useSession } from '@/lib/auth'
import { matchesNav } from '@/lib/nav'
import SignInLink from '@/components/ui/SignInLink'
import logoIcon from '@/assets/logo-icon.png'
import UserMenu from './UserMenu'

const publicItems = [
  { path: '/', label: 'Feed' },
  { path: '/about', label: 'About' },
  { path: '/pricing', label: 'Pricing' },
] as const

const accountItems = [
  { path: '/library', label: 'Library' },
  { path: '/settings', label: 'Settings' },
] as const

export default function TopNav() {
  const { isSignedIn } = useSession()
  const { pathname } = useLocation()
  const items = isSignedIn ? [...publicItems, ...accountItems] : publicItems
  // The letterhead lines up with the page under it: the paper page is the one wide layout.
  const wide = pathname.startsWith('/papers/')

  return (
    <header className={clsx('mx-auto w-full px-6', wide ? 'max-w-7xl' : 'max-w-3xl')}>
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 border-b border-stone-300 pt-6 pb-4">
        <Link
          to="/"
          className="font-display flex shrink-0 items-center gap-3 text-2xl leading-none font-semibold tracking-tight text-stone-900 sm:text-3xl"
        >
          <img
            src={logoIcon}
            alt=""
            className="logo-disc h-6 w-6 sm:h-7 sm:w-7"
            width={28}
            height={28}
            aria-hidden="true"
          />
          Arxivian
        </Link>
        <nav
          aria-label="Primary"
          className="flex min-w-0 flex-wrap items-center gap-x-4 gap-y-2 sm:gap-x-5"
        >
          {items.map(({ path, label }) => {
            const active = matchesNav(path, pathname)
            return (
              <Link
                key={path}
                to={path}
                aria-current={active ? 'page' : undefined}
                className={clsx(
                  'text-sm transition-colors duration-150',
                  active ? 'font-medium text-stone-900' : 'text-stone-600 hover:text-stone-900'
                )}
              >
                {label}
              </Link>
            )
          })}
          {isSignedIn ? <UserMenu /> : <SignInLink variant="button">Sign in</SignInLink>}
        </nav>
      </div>
    </header>
  )
}
