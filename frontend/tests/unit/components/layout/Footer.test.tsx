import { screen, fireEvent } from '@testing-library/react'
import Footer from '@/components/layout/Footer'
import { renderWithProviders } from '../../../helpers/renderWithProviders'

afterEach(() => {
  delete document.documentElement.dataset.theme
  localStorage.clear()
})

describe('Footer', () => {
  it('links to the privacy page', () => {
    renderWithProviders(<Footer />)
    expect(screen.getByRole('link', { name: 'Privacy' })).toHaveAttribute('href', '/privacy')
  })

  it('switches to the light theme and back, remembering the choice', () => {
    renderWithProviders(<Footer />)
    expect(document.documentElement.dataset.theme).toBeUndefined()

    fireEvent.click(screen.getByRole('button', { name: 'Light theme' }))
    expect(document.documentElement.dataset.theme).toBe('light')
    expect(localStorage.getItem('arxivian-theme')).toBe('light')

    fireEvent.click(screen.getByRole('button', { name: 'Dark theme' }))
    expect(document.documentElement.dataset.theme).toBeUndefined()
    expect(localStorage.getItem('arxivian-theme')).toBe('dark')
  })

  it('starts from a light theme that was already applied', () => {
    document.documentElement.dataset.theme = 'light'
    renderWithProviders(<Footer />)
    expect(screen.getByRole('button', { name: 'Dark theme' })).toBeInTheDocument()
  })
})
