import { applyTheme, currentTheme } from '@/lib/theme'

afterEach(() => {
  delete document.documentElement.dataset.theme
  document.head.querySelector('meta[name="theme-color"]')?.remove()
  localStorage.clear()
  vi.restoreAllMocks()
})

describe('theme', () => {
  it('is dark unless the document says light', () => {
    expect(currentTheme()).toBe('dark')
    document.documentElement.dataset.theme = 'light'
    expect(currentTheme()).toBe('light')
  })

  it('keeps the browser chrome colour in step with the theme', () => {
    const meta = document.createElement('meta')
    meta.name = 'theme-color'
    meta.content = '#151210'
    document.head.append(meta)

    applyTheme('light')
    expect(meta.content).toBe('#fafaf9')
    applyTheme('dark')
    expect(meta.content).toBe('#151210')
  })

  it('still switches when the store is unavailable', () => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('blocked')
    })
    expect(() => applyTheme('light')).not.toThrow()
    expect(currentTheme()).toBe('light')
  })
})
