// Theme preference: dark unless the visitor chose light. index.html applies the stored choice
// before first paint; the tokens for both live in index.css.
type Theme = 'dark' | 'light'

const STORAGE_KEY = 'arxivian-theme'
/** The page ground per theme (`--color-cream`), mirrored into the browser chrome colour. */
const CHROME_COLOR: Record<Theme, string> = { dark: '#151210', light: '#fafaf9' }

export function currentTheme(): Theme {
  return document.documentElement.dataset.theme === 'light' ? 'light' : 'dark'
}

export function applyTheme(theme: Theme): void {
  if (theme === 'light') document.documentElement.dataset.theme = 'light'
  else delete document.documentElement.dataset.theme
  document.querySelector('meta[name="theme-color"]')?.setAttribute('content', CHROME_COLOR[theme])
  try {
    localStorage.setItem(STORAGE_KEY, theme)
  } catch {
    // Private mode or a blocked store: the choice lasts for this page only.
  }
}
