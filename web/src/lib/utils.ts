import { clsx, type ClassValue } from 'clsx'
import { twMerge } from 'tailwind-merge'

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

export function assessmentChatPath(taskId: string | null | undefined, sessionId: string) {
  if (!taskId) return `/tasks?session=${encodeURIComponent(sessionId)}`
  const params = new URLSearchParams({ chat: 'open', session: sessionId })
  return `/tasks/${encodeURIComponent(taskId)}?${params.toString()}`
}
