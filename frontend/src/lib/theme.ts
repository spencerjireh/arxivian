// Theme preference: dark unless the visitor chose light. index.html applies the stored choice
// before first paint; the tokens for both live in index.css.
export type Theme = 'dark' | 'light'

const STORAGE_KEY = 'arxivian-theme'

export function currentTheme(): Theme {
  return document.documentElement.dataset.theme === 'light' ? 'light' : 'dark'
}

export function applyTheme(theme: Theme): void {
  if (theme === 'light') document.documentElement.dataset.theme = 'light'
  else delete document.documentElement.dataset.theme
  try {
    localStorage.setItem(STORAGE_KEY, theme)
  } catch {
    // Private mode or a blocked store: the choice lasts for this page only.
  }
}
