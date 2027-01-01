import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { apiGet, apiSend, type Page } from '@/api/client'
import type { ChatMessageItem, ChatSessionItem } from '@/api/types'
import { Button } from './ui/button'
import { Textarea } from './ui/controls'
import { SafeMarkdown } from './SafeMarkdown'

export type ReviewTarget = {
  role: 'worker' | 'retester' | 'reporter'
  subject: string
  title: string
  session?: string | null
}
type Thread = { draft: string; history: string[]; pending?: string; error?: string }
const blank: Thread = { draft: '', history: [] }

function RetestTranscript({ taskId, session }: { taskId: string; session: string }) {
  const path = '/api/chat/sessions/' + encodeURIComponent(session)
  const transcript = useQuery({
    queryKey: ['review-transcript', taskId, session],
    queryFn: async () => {
      const info = await apiGet<ChatSessionItem>(path)
      if (info.engagement_id !== taskId || info.kind !== 'retest') throw new Error('Wrong session')
      const result = await apiGet<Page<ChatMessageItem>>(path + '/messages?limit=200')
      return result.items
        .filter((m) => m.role === 'assistant' || m.role === 'user')
        .sort((a, b) => a.id - b.id)
    },
    refetchInterval: 10000,
  })
  return (
    <details className="rounded-lg border border-border p-3 text-xs">
      <summary className="cursor-pointer font-semibold">Recorded retest conversation</summary>
      {transcript.isLoading
        ? 'Loading…'
        : transcript.isError
          ? 'Transcript unavailable'
          : !transcript.data?.length
            ? 'No recorded messages yet.'
            : transcript.data.map((m) => (
                <div key={m.id} className="mt-3 whitespace-pre-wrap break-words">
                  <strong>{m.role === 'user' ? 'Request' : 'Retester'}</strong>
                  <p>{m.content}</p>
                </div>
              ))}
      <p className="mt-2 text-muted-foreground">Recent messages only. Tool output is hidden.</p>
    </details>
  )
}

export function ReviewChat({ taskId, target }: { taskId: string; target: ReviewTarget | null }) {
  const [threads, setThreads] = useState<Record<string, Thread>>({})
  const [copied, setCopied] = useState('')
  const log = useRef<HTMLDivElement>(null)
  const key = target ? target.role + '/' + target.subject : ''
  const thread = threads[key] || blank
  useEffect(() => {
    if (log.current) log.current.scrollTop = log.current.scrollHeight
  }, [key, thread.history, thread.pending])
  if (!target) return null
  const writer = target.role === 'reporter'
  const update = (change: Partial<Thread>) =>
    setThreads((all) => ({ ...all, [key]: { ...(all[key] || blank), ...change } }))
  const send = async (question: string) => {
    if (!question.trim() || thread.pending) return
    update({ pending: question, error: undefined })
    try {
      const res = await apiSend<{ answer: string }>(
        'POST',
        '/api/tasks/' + encodeURIComponent(taskId) + '/review-chat',
        {
          role: target.role,
          subject: target.subject,
          question,
          history: thread.history.slice(-8),
        },
      )
      update({ history: [...thread.history, question, res.answer], draft: '', pending: undefined })
    } catch (e) {
      update({ pending: undefined, error: e instanceof Error ? e.message : 'Review unavailable' })
    }
  }
  const suggestions = writer
    ? ['Draft an executive summary', 'Explain the limits of these results']
    : target.role === 'worker'
      ? ['What is the latest status?', 'When was the last heartbeat?']
      : ['What was the verdict?', 'How much evidence was recorded?']
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      <div className="rounded-lg border border-border bg-card p-3 text-xs">
        <strong className="block break-words text-sm">{target.title}</strong>
        <p className="mt-1 text-muted-foreground">
          {writer
            ? 'Drafts use finding counts by severity and status. Nothing is published automatically.'
            : 'Read-only Q&A based on saved status and timing. Messages do not reach the running agent.'}
        </p>
      </div>
      <div ref={log} className="min-h-0 flex-1 space-y-3 overflow-auto text-sm" role="log">
        {target.session && <RetestTranscript key={target.session} taskId={taskId} session={target.session} />}
        {!thread.history.length && !thread.pending && (
          <div className="grid gap-2">
            {suggestions.map((q) => (
              <button
                className="rounded-lg border border-border p-3 text-left hover:bg-accent"
                key={q}
                onClick={() => update({ draft: q })}
              >
                {q}
              </button>
            ))}
          </div>
        )}
        {thread.history.map((text, i) =>
          i % 2 === 0 ? (
            <p className="ml-5 break-words rounded-lg bg-primary p-3 text-primary-foreground" key={i}>
              {text}
            </p>
          ) : (
            <div key={i} className="rounded-lg border border-border bg-card p-3">
              <strong className="text-xs text-teal-700 dark:text-teal-300">
                {writer ? 'Report writer' : 'Record review'}
              </strong>
              <SafeMarkdown text={text} />
              {writer && (
                <Button
                  variant="outline"
                  size="sm"
                  className="mt-3"
                  onClick={async () => {
                    try {
                      await navigator.clipboard.writeText(text)
                      setCopied(key + i)
                    } catch {
                      update({ error: 'Select the text to copy it manually.' })
                    }
                  }}
                >
                  {copied === key + i ? 'Copied' : 'Copy draft'}
                </Button>
              )}
            </div>
          ),
        )}
        {thread.pending && <p role="status">Preparing response…</p>}
      </div>
      {thread.error && (
        <p role="alert" className="text-xs text-red-700 dark:text-red-300">
          {thread.error}
        </p>
      )}
      <form
        className="space-y-2"
        onSubmit={(e) => {
          e.preventDefault()
          void send(thread.draft)
        }}
      >
        <Textarea
          aria-label="Review question"
          value={thread.draft}
          disabled={!!thread.pending}
          maxLength={2000}
          onChange={(e) => update({ draft: e.target.value })}
          placeholder={writer ? 'Ask for a draft or revision…' : 'Ask about this record…'}
        />
        <div className="flex items-center gap-3 text-xs">
          <span className="text-muted-foreground">
            This page only · Last 4 exchanges sent to the configured model
          </span>
          <Button size="sm" type="submit" disabled={!!thread.pending || !thread.draft.trim()}>
            Send
          </Button>
        </div>
      </form>
    </div>
  )
}
