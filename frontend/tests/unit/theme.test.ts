// Guards the dark theme: index.css re-points palette variables instead of using `dark:`
// variants, so a palette step or a hex it does not know about silently stays light.
import { readFileSync } from 'node:fs'

const css = readFileSync('src/index.css', 'utf8')

const sources = import.meta.glob<string>('/src/**/*.{ts,tsx}', {
  query: '?raw',
  import: 'default',
  eager: true,
})

const HUES =
  'red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose|slate|gray|zinc|neutral'
const UTILITY = new RegExp(`\\b[a-z-]+-((?:${HUES})-\\d{2,3})\\b`, 'g')
const HEX_UTILITY = /\b[a-z-]+-\[#[0-9a-fA-F]{3,8}\]/g

/** Deliberately the same on both themes: the code block keeps its own dark ground. */
const FIXED = new Set(['bg-[#282c34]', 'text-[#d6d3d1]'])

function darkBlock(): string {
  const start = css.indexOf(":root:not([data-theme='light']) {")
  expect(start).toBeGreaterThan(-1)
  return css.slice(start, css.indexOf('\n}\n', start))
}

describe('dark theme tokens', () => {
  it('re-points every Tailwind palette step the components use', () => {
    const mapped = new Set([...darkBlock().matchAll(/--color-([a-z]+-\d{2,3}):/g)].map((m) => m[1]))
    const missing = new Set<string>()
    for (const [file, text] of Object.entries(sources)) {
      for (const match of text.matchAll(UTILITY)) {
        if (!mapped.has(match[1])) missing.add(`${match[1]} (${file})`)
      }
    }
    expect([...missing]).toEqual([])
  })

  it('has no hard-coded hex colour in a utility class', () => {
    const found: string[] = []
    for (const [file, text] of Object.entries(sources)) {
      for (const match of text.matchAll(HEX_UTILITY)) {
        if (!FIXED.has(match[0])) found.push(`${match[0]} (${file})`)
      }
    }
    expect(found).toEqual([])
  })
})
