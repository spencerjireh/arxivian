// Public pages: site footer with the privacy link and the theme switch.
import { useState } from 'react'
import { Link } from 'react-router-dom'
import { applyTheme, currentTheme } from '@/lib/theme'

const Footer = () => {
  const [theme, setTheme] = useState(currentTheme)
  const next = theme === 'dark' ? 'light' : 'dark'

  return (
    <footer className="border-t border-stone-200">
      <div className="mx-auto max-w-3xl px-6 py-8">
        <div className="flex flex-wrap items-center justify-center gap-x-3 gap-y-1 text-sm text-stone-500">
          <p>2026 Arxivian. Built for people who implement papers.</p>
          <span className="text-stone-300" aria-hidden="true">
            |
          </span>
          <Link to="/privacy" className="transition-colors duration-150 hover:text-stone-900">
            Privacy
          </Link>
          <span className="text-stone-300" aria-hidden="true">
            |
          </span>
          <button
            type="button"
            onClick={() => {
              applyTheme(next)
              setTheme(next)
            }}
            className="transition-colors duration-150 hover:text-stone-900"
          >
            {next === 'light' ? 'Light theme' : 'Dark theme'}
          </button>
        </div>
      </div>
    </footer>
  )
}

export default Footer
