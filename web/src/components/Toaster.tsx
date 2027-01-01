import { createContext, useCallback, useContext, useState, type ReactNode } from 'react'
import { X } from 'lucide-react'
import { Button } from '@/components/ui/button'

interface ToastItem {
  id: number
  title: string
  description?: string
  tone?: 'success' | 'error' | 'info'
  actionLabel?: string
  onAction?: () => void
}

interface ToastContextValue {
  pushToast: (t: Omit<ToastItem, 'id'>) => void
}

const ToastCtx = createContext<ToastContextValue>({ pushToast: () => {} })

export function useToast(): ToastContextValue {
  return useContext(ToastCtx)
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([])

  const pushToast = useCallback((t: Omit<ToastItem, 'id'>) => {
    const id = Date.now() + Math.floor(Math.random() * 1000)
    setItems((prev) => [...prev.slice(-4), { ...t, id }])
    window.setTimeout(() => {
      setItems((prev) => prev.filter((x) => x.id !== id))
    }, 8000)
  }, [])

  const dismiss = (id: number) => setItems((prev) => prev.filter((x) => x.id !== id))

  return (
    <ToastCtx.Provider value={{ pushToast }}>
      {children}
      <div role="region" className="pointer-events-none fixed right-4 top-16 z-[60] flex w-full max-w-sm flex-col gap-2" aria-label="Notifications">
        {items.map((t) => (
          <div
            key={t.id}
            role={t.tone === 'error' ? 'alert' : 'status'}
            className={`pointer-events-auto rounded-lg border p-4 shadow-lg ${
              t.tone === 'error'
                ? 'border-red-600 bg-red-50 text-red-950 dark:bg-red-950 dark:text-red-50'
                : t.tone === 'success'
                  ? 'border-emerald-700 bg-emerald-50 text-emerald-950 dark:bg-emerald-950 dark:text-emerald-50'
                  : 'border-border bg-card text-card-foreground'
            }`}
          >
            <div className="flex items-start justify-between gap-2">
              <div>
                <p className="text-sm font-semibold">{t.title}</p>
                {t.description ? <p className="mt-1 text-xs">{t.description}</p> : null}
                {t.actionLabel && t.onAction ? (
                  <Button
                    size="sm"
                    variant="outline"
                    className="mt-2"
                    onClick={() => {
                      t.onAction?.()
                      dismiss(t.id)
                    }}
                  >
                    {t.actionLabel}
                  </Button>
                ) : null}
              </div>
              <Button size="sm" variant="ghost" onClick={() => dismiss(t.id)} aria-label="Dismiss notification">
                <X className="h-4 w-4" aria-hidden="true" />
              </Button>
            </div>
          </div>
        ))}
      </div>
    </ToastCtx.Provider>
  )
}
