// App shell: the letterhead every page opens with, set in the page column and identical on
// every route (wordmark to the feed, About, Pricing, then the account menu or Sign in). It
// scrolls away with the page; the dock carries what has to stay in reach.
import { Link, useLocation } from 'react-router-dom'
import clsx from 'clsx'
import { useSession } from '@/lib/auth'
import SignInLink from '@/components/ui/SignInLink'
import logoIcon from '@/assets/logo-icon.png'
import UserMenu from './UserMenu'

const items = [
  { path: '/about', label: 'About' },
  { path: '/pricing', label: 'Pricing' },
] as const

export default function TopNav() {
  const { isSignedIn } = useSession()
  const { pathname } = useLocation()

  return (
    <header className="page-column">
      <div className="flex items-center justify-between gap-4 border-b border-stone-300 pt-6 pb-4">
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
        <nav aria-label="Primary" className="flex min-w-0 items-center gap-x-4 sm:gap-x-5">
          {items.map(({ path, label }) => {
            const active = pathname === path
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
