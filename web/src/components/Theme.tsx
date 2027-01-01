import { createContext, useContext, useEffect, useLayoutEffect, useState, type ReactNode } from 'react'
import { Moon, Sun } from 'lucide-react'
import { Button } from './ui/button'

export type Theme = 'light' | 'dark' | 'system'
const ThemeContext = createContext<{ theme: Theme; dark: boolean; setTheme: (theme: Theme) => void } | null>(null)

function initialTheme(): Theme {
  try {
    const saved = localStorage.getItem('mendicant_theme')
    if (saved === 'light' || saved === 'system') return saved
  } catch { /* Storage is optional. */ }
  return 'dark'
}

export function ThemeProvider({ children }: { children: ReactNode }) {
  const [theme, setTheme] = useState(initialTheme)
  const [systemDark, setSystemDark] = useState(() => matchMedia('(prefers-color-scheme: dark)').matches)
  const dark = theme === 'system' ? systemDark : theme === 'dark'
  useEffect(() => {
    const system = matchMedia('(prefers-color-scheme: dark)')
    const update = () => setSystemDark(system.matches)
    system.addEventListener('change', update)
    return () => system.removeEventListener('change', update)
  }, [])
  useLayoutEffect(() => {
    document.documentElement.classList.toggle('dark', dark)
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', dark ? '#0f1012' : '#f6f7f9')
    try {
      localStorage.setItem('mendicant_theme', theme)
    } catch { /* Private browsing can restrict local storage. */ }
  }, [dark, theme])
  return <ThemeContext.Provider value={{ theme, dark, setTheme }}>{children}</ThemeContext.Provider>
}

export function useTheme() {
  const ctx = useContext(ThemeContext)
  if (!ctx) throw new Error('useTheme must be used inside ThemeProvider')
  return ctx
}

export function ThemeSwitch() {
  const { dark, setTheme } = useTheme()
  const label = dark ? 'Switch to light theme' : 'Switch to dark theme'
  return (
    <Button variant="ghost" size="icon" aria-label={label} title={label} onClick={() => setTheme(dark ? 'light' : 'dark')}>
      {dark ? <Sun size={18} /> : <Moon size={18} />}
    </Button>
  )
}
