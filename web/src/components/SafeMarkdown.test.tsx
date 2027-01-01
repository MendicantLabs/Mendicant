import { render } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { SafeMarkdown } from './SafeMarkdown'

describe('SafeMarkdown XSS protection', () => {
  it('neutralizes script tags, img onerror handlers and javascript: links', () => {
    const w = window as unknown as { __xss?: number }
    delete w.__xss
    const { container } = render(
      <SafeMarkdown
        text={'Hello <img src=x onerror="window.__xss=1"> and <script>window.__xss=2</script> [x](javascript:alert(1))'}
      />,
    )
    expect(w.__xss).toBeUndefined()
    expect(container.querySelector('script')).toBeNull()
    const imgs = container.querySelectorAll('img')
    expect(imgs.length).toBe(0)
    const links = Array.from(container.querySelectorAll('a'))
    for (const a of links) {
      expect((a.getAttribute('href') || '').toLowerCase().startsWith('javascript:')).toBe(false)
    }
  })

  it('renders https links safely with noopener noreferrer', () => {
    const { container } = render(<SafeMarkdown text="[Example](https://example.com/path)" />)
    const a = container.querySelector('a')
    expect(a).not.toBeNull()
    expect(a!.getAttribute('href')).toBe('https://example.com/path')
    expect(a!.getAttribute('rel')).toContain('noopener')
  })
})
