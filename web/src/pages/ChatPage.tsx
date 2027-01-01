import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Plus, Square, X } from 'lucide-react'
import { apiGet, apiSend, type Page } from '@/api/client'
import type { ApprovalItem, AssetItem, ChatMessageItem, ChatSessionItem, LlmProfile, TaskItem } from '@/api/types'
import { useMendicantEvents } from '@/hooks/useMendicantEvents'
import { useToast } from '@/components/Toaster'
import { ApprovalCard } from '@/components/ApprovalCard'
import { SafeMarkdown } from '@/components/SafeMarkdown'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Select, Textarea } from '@/components/ui/controls'
import { EmptyState, ErrorBanner, LoadingBlock } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'

export function ChatPanel({
  fixedTaskId,
  embedded = false,
  sessionScope,
}: {
  fixedTaskId?: string
  embedded?: boolean
  sessionScope?: 'all' | 'standalone' | string
}) {
  const [searchParams, setSearchParams] = useSearchParams()
  const location = useLocation()
  const requestedSessionId = searchParams.get('session') || ''
  const qc = useQueryClient()
  const { pushToast } = useToast()
  const events = useMendicantEvents()
  const [tabFilter, setTabFilter] = useState<'all' | 'task' | 'standalone'>('all')
  const [embeddedScope, setEmbeddedScope] = useState<'all' | 'assessment'>('all')
  const [newChatTarget, setNewChatTarget] = useState('standalone')
  const effectiveScope = sessionScope !== undefined
    ? sessionScope
    : embedded && fixedTaskId
      ? embeddedScope === 'all' ? 'all' : fixedTaskId
      : fixedTaskId || 'all'
  const scopeIsTask = effectiveScope !== 'all' && effectiveScope !== 'standalone'
  const [selectedId, setSelectedId] = useState<string>(() => (effectiveScope === 'all' ? requestedSessionId : ''))
  const [drafts, setDrafts] = useState<Record<string,string>>({})
  const [streamText, setStreamText] = useState('')
  const [contextOpen, setContextOpen] = useState(!embedded)
  const [autoModalOpen, setAutoModalOpen] = useState(false)
  const [autoAck, setAutoAck] = useState(false)
  const [sendError, setSendError] = useState<string | null>(null)
  const bottomRef = useRef<HTMLDivElement | null>(null)

  const sessionsQ = useQuery({
    queryKey: ['chat', 'sessions', effectiveScope],
    queryFn: () =>
      apiGet<Page<ChatSessionItem>>(
        `/api/chat/sessions?limit=200&archived=false${effectiveScope !== 'all' ? `&engagement_id=${encodeURIComponent(effectiveScope)}` : ''}`,
      ),
  })
  const targetTasksQ = useQuery({
    queryKey: ['tasks', 'chat-new-targets'],
    queryFn: () => apiGet<Page<TaskItem>>('/api/tasks?limit=200'),
    enabled: effectiveScope === 'all',
  })

  const sessions = useMemo(() => {
    const all = sessionsQ.data?.items || []
    if (effectiveScope !== 'all') {
      return scopeIsTask || fixedTaskId ? all.filter((s) => s.kind !== 'retest' && (!fixedTaskId || s.engagement_id === fixedTaskId)) : all
    }
    return all.filter((s) => {
      if (tabFilter === 'task') return Boolean(s.engagement_id) || s.kind === 'task' || s.kind === 'retest'
      if (tabFilter === 'standalone') return !s.engagement_id && s.kind !== 'task'
      return true
    })
  }, [sessionsQ.data, tabFilter, effectiveScope, scopeIsTask, fixedTaskId])

  const activeSessionId = (fixedTaskId || sessionScope !== undefined)
    ? selectedId || sessions[0]?.id || ''
    : selectedId || searchParams.get('session') || sessions[0]?.id || ''

  const input = drafts[activeSessionId] || ''
  const setInput = (text: string) => setDrafts(prev => ({...prev, [activeSessionId]: text}))
  useEffect(() => {
    setStreamText('')
    setSendError(null)
  }, [activeSessionId])

  function handleNewChat() {
    if (effectiveScope === 'all') {
      newChatMut.mutate(newChatTarget === 'standalone' ? undefined : newChatTarget)
    } else if (effectiveScope === 'standalone') {
      newChatMut.mutate(undefined)
    } else {
      newChatMut.mutate(effectiveScope)
    }
  }

  const sessionQ = useQuery({
    queryKey: ['chat', 'session', activeSessionId],
    queryFn: () => apiGet<ChatSessionItem & { active_run_id?: string | null }>(`/api/chat/sessions/${encodeURIComponent(activeSessionId)}`),
    enabled: Boolean(activeSessionId),
  })
  const session = sessionQ.data || sessions.find((s) => s.id === activeSessionId) || null

  // Navigation-only selection sync: never auto-creates a session on page view.
  // A direct deep link may be older than the bounded session list, but it still
  // must validate against the mounted scope before it can override the fallback.
  useEffect(() => {
    if (sessionsQ.isLoading || sessionsQ.isError) return
    if (selectedId && sessions.some((s) => s.id === selectedId)) return
    if (selectedId && selectedId === requestedSessionId) {
      if (sessionQ.isLoading) return
      const direct = sessionQ.data
      const directInScope = direct && (
        effectiveScope === 'all'
        || (effectiveScope === 'standalone' ? !direct.engagement_id : direct.engagement_id === effectiveScope)
      )
      if (directInScope) return
    }
    const fallback = sessions[0]?.id || ''
    if (selectedId !== fallback) setSelectedId(fallback)
  }, [effectiveScope, requestedSessionId, selectedId, sessionQ.data, sessionQ.isLoading, sessions, sessionsQ.isLoading, sessionsQ.isError])

  // Apply deep links after fallback synchronization so a reused panel cannot
  // overwrite the new request with the previous render's selection.
  useEffect(() => {
    if (!requestedSessionId) return
    if (embedded && fixedTaskId) setEmbeddedScope('all')
    setTabFilter('all')
    setSelectedId(requestedSessionId)
  }, [embedded, fixedTaskId, requestedSessionId, location.key])

  const participantReadOnly = session?.kind === 'retest'
    || Boolean(session?.participant_role && session.participant_role !== 'main_agent')

  const messagesQ = useQuery({
    queryKey: ['chat', 'messages', activeSessionId],
    queryFn: async () => {
      const res = await apiGet<{ items: ChatMessageItem[]; active_run: { id: string; partial_text?: string } | null }>(
        `/api/chat/sessions/${encodeURIComponent(activeSessionId)}/messages?limit=200`,
      )
      return { items: [...res.items].sort((a, b) => a.id - b.id), active_run: res.active_run }
    },
    enabled: Boolean(activeSessionId),
  })

  const activeRun = messagesQ.data?.active_run || null

  useEffect(() => {
    if (!activeRun) setStreamText('')
  }, [activeRun])

  useEffect(() => {
    return events.subscribe((ev) => {
      if (ev.session_id !== activeSessionId && ev.payload?.session_id !== activeSessionId) return
      if (ev.kind === 'chat.delta_batch') {
        const piece = String(ev.payload?.text_delta || '')
        if (piece) setStreamText((prev) => prev + piece)
      } else if (ev.kind === 'chat.message_created' || ev.kind === 'chat.run_completed' || ev.kind === 'chat.run_failed' || ev.kind === 'chat.run_cancelled') {
        if (ev.kind !== 'chat.message_created' || ev.payload?.role === 'assistant') {
          setStreamText('')
          void qc.invalidateQueries({ queryKey: ['chat', 'messages', activeSessionId] })
          void qc.invalidateQueries({ queryKey: ['chat', 'sessions'] })
        }
      }
    })
  }, [events, activeSessionId, qc])

  useEffect(() => {
    const container = bottomRef.current?.parentElement
    if (container) container.scrollTop = container.scrollHeight
  }, [messagesQ.data?.items.length, streamText])

  const profilesQ = useQuery({ queryKey: ['llm-profiles', 'chat'], queryFn: () => apiGet<Page<LlmProfile>>('/api/llm-profiles') })
  const pendingApprovalsQ = useQuery({
    queryKey: ['approvals', 'chat-inline', session?.engagement_id || 'none'],
    queryFn: () => apiGet<Page<ApprovalItem>>('/api/approvals?status=pending&limit=50'),
    enabled: Boolean(session),
  })
  const inlineApprovals = (pendingApprovalsQ.data?.items || []).filter((a) =>
    session?.engagement_id ? a.engagement_id === session.engagement_id : false,
  )

  const sendMut = useMutation({
    mutationFn: (content: string) =>
      apiSend('POST', `/api/chat/sessions/${encodeURIComponent(activeSessionId)}/messages`, {
        content,
        steer_active_run: Boolean(activeRun),
      }),
    onSuccess: () => {
      setInput('')
      setSendError(null)
      void qc.invalidateQueries({ queryKey: ['chat', 'messages', activeSessionId] })
      void qc.invalidateQueries({ queryKey: ['chat', 'sessions'] })
    },
    onError: (err) => setSendError(err instanceof Error ? err.message : String(err)),
  })

  const newChatMut = useMutation({
    mutationFn: (taskId?: string) =>
      apiSend<ChatSessionItem>('POST', '/api/chat/sessions', taskId ? { engagement_id: taskId, title: 'Task chat', mode: 'guided' } : { title: 'New chat', mode: 'recon' }),
    onSuccess: (s) => {
      qc.setQueryData<Page<ChatSessionItem>>(['chat', 'sessions', effectiveScope], old =>
        old ? {...old, items:[s, ...old.items.filter(item=>item.id!==s.id)]} : old)
      setSelectedId(s.id)
      if (!embedded && sessionScope === undefined) setSearchParams({ session: s.id })
      void qc.invalidateQueries({ queryKey: ['chat', 'sessions'] })
    },
    onError: (err) => pushToast({ title: 'Create chat failed', description: String(err), tone: 'error' }),
  })

  const patchSessionMut = useMutation({
    mutationFn: (body: Record<string, unknown>) => apiSend('PATCH', `/api/chat/sessions/${encodeURIComponent(activeSessionId)}`, body),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['chat', 'session', activeSessionId] })
      void qc.invalidateQueries({ queryKey: ['chat', 'sessions'] })
    },
    onError: (err) => pushToast({ title: 'Session update failed', description: String(err), tone: 'error' }),
  })

  const contextAssetsQ = useQuery({
    queryKey: ['assets', 'chat-context', session?.engagement_id || 'none'],
    queryFn: () => apiGet<Page<AssetItem>>('/api/assets?limit=20'),
    enabled: Boolean(contextOpen && session?.engagement_id),
  })

  return (
    <div className={`flex flex-col gap-3 ${embedded ? 'min-h-0 flex-1 overflow-y-auto' : 'lg:flex-row lg:h-[calc(100vh-110px)]'}`} data-testid="chat-panel">
      {(!fixedTaskId || embedded) ? (
        <aside className={`w-full shrink-0 overflow-y-auto rounded-lg border border-border bg-card lg:w-64 ${embedded ? 'max-h-80' : ''}`} aria-label="Chat sessions">
          <div className="border-b border-border p-3">
            {embedded && fixedTaskId ? (
              <div className="mb-2">
                <label htmlFor="chat-session-scope" className="mb-1 block text-[11px] font-medium text-muted-foreground">Session scope</label>
                <Select
                  id="chat-session-scope"
                  aria-label="Chat session scope"
                  className="h-8 text-xs"
                  value={embeddedScope}
                  onChange={(e) => {
                    setEmbeddedScope(e.target.value as 'all' | 'assessment')
                    setSelectedId('')
                    setStreamText('')
                    setSendError(null)
                  }}
                >
                  <option value="all">All sessions</option>
                  <option value="assessment">This assessment</option>
                </Select>
              </div>
            ) : null}
            {effectiveScope === 'all' ? (
              <div className="mb-2 flex flex-wrap gap-1" role="tablist" aria-label="Session filter">
                {(['all', 'task', 'standalone'] as const).map((t) => (
                  <Button key={t} size="sm" variant={tabFilter === t ? 'default' : 'outline'} role="tab" aria-selected={tabFilter === t} onClick={() => setTabFilter(t)}>
                    {t === 'all' ? 'All' : t === 'task' ? 'Task chats' : 'Standalone'}
                  </Button>
                ))}
              </div>
            ) : null}
            {effectiveScope === 'all' ? (
              <div className="mb-2">
                <label htmlFor="new-chat-target" className="mb-1 block text-[11px] font-medium text-muted-foreground">New chat target</label>
                <Select id="new-chat-target" aria-label="New chat target context" className="h-8 text-xs" value={newChatTarget} onChange={(e) => setNewChatTarget(e.target.value)}>
                  <option value="standalone">Standalone (unassigned)</option>
                  {(targetTasksQ.data?.items || []).filter((tk) => !tk.archived).map((tk) => (
                    <option key={tk.id} value={tk.id}>{tk.name}</option>
                  ))}
                </Select>
              </div>
            ) : null}
            <Button size="sm" className="w-full" onClick={handleNewChat} disabled={newChatMut.isPending}>
              <Plus className="mr-1 h-4 w-4" aria-hidden="true" />New chat
            </Button>
          </div>
          <ul className="divide-y divide-border">
            {sessions.map((s) => (
              <li key={s.id}>
                <button
                  type="button"
                  onClick={() => { setSelectedId(s.id); if (!embedded && sessionScope === undefined) setSearchParams({ session: s.id }) }}
                  aria-current={activeSessionId === s.id ? 'true' : undefined}
                  className={`w-full p-3 text-left text-sm hover:bg-accent ${activeSessionId === s.id ? 'bg-accent' : ''}`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate font-medium">{s.title}</span>
                    {s.active_run_id ? <span className="h-2 w-2 animate-spin rounded-full border-2 border-blue-600 border-t-transparent" aria-label="Active run" /> : null}
                  </div>
                  <div className="mt-1 flex items-center gap-1.5 text-xs text-muted-foreground">
                    <Badge variant="outline">{s.mode}</Badge>
                    <span>{s.kind}</span>
                  </div>
                </button>
              </li>
            ))}
          </ul>
        </aside>
      ) : null}

      {embedded && sessionsQ.error && <ErrorBanner error={sessionsQ.error} onRetry={()=>void sessionsQ.refetch()}/>}
      <section className={`flex min-w-0 flex-1 flex-col rounded-lg border border-border bg-card ${embedded ? 'min-h-[min(24rem,65dvh)]' : ''}`} aria-label="Conversation">
        {session ? (
          <div className="space-y-2 border-b border-border p-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex min-w-0 items-center gap-2">
                <h2 className="truncate text-base font-semibold">{session.title}</h2>
                {session.engagement_id ? (
                  <Link to={`/tasks/${encodeURIComponent(session.engagement_id)}`} className="rounded bg-secondary px-2 py-0.5 text-xs underline">Bound task</Link>
                ) : null}
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {activeRun ? (
                  <Button size="sm" variant="destructive" onClick={() => apiSend('POST', `/api/chat/runs/${encodeURIComponent(activeRun.id)}/cancel`, {}).then(() => void messagesQ.refetch())}>
                    <Square className="mr-1 h-3 w-3" aria-hidden="true" />Cancel run
                  </Button>
                ) : null}
                <Button size="sm" variant="ghost" onClick={() => setContextOpen(!contextOpen)}>{contextOpen ? 'Hide context' : 'Show context'}</Button>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <div className="flex items-center gap-1" role="group" aria-label="Session mode">
                {(['recon', 'guided', 'auto'] as const).map((m) => (
                  <Button
                    key={m}
                    size="sm"
                    variant={session.mode === m ? 'default' : 'outline'}
                    disabled={participantReadOnly}
                    onClick={() => { if (m === 'auto') setAutoModalOpen(true); else patchSessionMut.mutate({ mode: m }) }}
                  >
                    {m.charAt(0).toUpperCase() + m.slice(1)}
                  </Button>
                ))}
              </div>
              <label htmlFor="chat-model-select" className="sr-only">Session model profile override</label>
              <Select
                id="chat-model-select"
                className="h-8 w-56 text-xs"
                disabled={participantReadOnly}
                value={session.llm_profile_id || ''}
                onChange={(e) => patchSessionMut.mutate({ llm_profile_id: e.target.value || null })}
              >
                <option value="">Role default model</option>
                {(profilesQ.data?.items || []).filter((p) => p.enabled !== false).map((p) => <option key={p.id} value={p.id}>{p.name} ({p.model})</option>)}
              </Select>
            </div>
          </div>
        ) : null}

        <div className="flex-1 space-y-3 overflow-y-auto p-3" data-testid="chat-messages" aria-live="polite">
          {messagesQ.isLoading ? <LoadingBlock /> : null}
          {messagesQ.error ? <ErrorBanner error={messagesQ.error} onRetry={() => void messagesQ.refetch()} /> : null}
          {sessionsQ.isLoading && <LoadingBlock />}
          {!activeSessionId && sessionsQ.isSuccess ? (
            <EmptyState
              title="No chat session selected"
              description="Viewing this page never creates a session. Choose an existing session or explicitly start a new chat."
              actionLabel={newChatMut.isPending ? 'Starting...' : 'Start chat session'}
              onAction={handleNewChat}
            />
          ) : null}

          {(messagesQ.data?.items || []).map((m) => {
            if (m.role === 'user') {
              return (
                <div key={m.id} data-testid={`chat-message-${m.id}`} className="ml-auto max-w-xl rounded-lg bg-primary p-3 text-primary-foreground">
                  <p className="whitespace-pre-wrap text-sm">{m.content || ''}</p>
                </div>
              )
            }
            if (m.role === 'assistant') {
              return (
                <div key={m.id} data-testid={`chat-message-${m.id}`} className="rounded-lg border border-border bg-background p-3">
                  <p className="mb-1 text-xs font-semibold text-muted-foreground">Assistant</p>
                  <SafeMarkdown text={m.content || ''} />
                </div>
              )
            }
            return (
              <details key={m.id} data-testid={`chat-tool-${m.id}`} className="rounded-md border border-border bg-muted/40 p-2 text-xs">
                <summary className="cursor-pointer font-mono font-medium">
                  {m.payload?.is_verdict_tool ? 'Verdict' : m.payload?.tool_name || 'Tool result'} {m.payload?.retrieval_status ? `(retrieval ${m.payload.retrieval_status})` : (m.payload?.is_error ? '(error)' : '(ok)')} {m.payload?.source_exit_status ? `(source ${m.payload.source_exit_status})` : ''} {m.payload?.conclusion ? `-> ${m.payload.conclusion}` : ''}
                </summary>
                <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap font-mono">{m.content || ''}</pre>
                {m.payload?.artifact_id ? (
                  <a className="mt-1 inline-block underline" href={`/api/artifacts/${encodeURIComponent(m.payload.artifact_id)}/raw`}>Download full output</a>
                ) : null}
              </details>
            )
          })}

          {streamText ? (
            <div className="rounded-lg border border-blue-500/60 bg-background p-3" data-testid="chat-streaming-bubble">
              <p className="mb-1 text-xs font-semibold text-blue-700 dark:text-blue-300">Assistant streaming...</p>
              <SafeMarkdown text={streamText} />
            </div>
          ) : null}

          {inlineApprovals.length > 0 ? (
            <div className="space-y-2">
              <h3 className="text-xs font-semibold uppercase text-muted-foreground">Pending approvals for this task</h3>
              {inlineApprovals.map((a) => <ApprovalCard key={a.id} approval={a} />)}
            </div>
          ) : null}
          <div ref={bottomRef} />
        </div>

        {sendError ? <p role="alert" className="px-3 text-xs text-red-700 dark:text-red-300">{sendError}</p> : null}
        {participantReadOnly ? (
          <div className="border-t border-border p-3 text-xs text-muted-foreground">
            <p>This participant transcript is read-only. New messages must use the durable oversight participant thread.</p>
            {session?.engagement_id ? (
            <Link
              to={`/tasks/${encodeURIComponent(session.engagement_id)}?tab=agents${session.participant_subject_id ? `&agent=${encodeURIComponent(`${session.participant_role || 'retester'}:${session.participant_subject_id}`)}` : ''}`}
              className="mt-2 inline-block min-h-11 underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:min-h-9"
            >
              Open oversight participant conversation
            </Link>
            ) : null}
          </div>
        ) : (
        <form
          className="border-t border-border p-3"
          onSubmit={(e) => { e.preventDefault(); if (input.trim() && activeSessionId && !sendMut.isPending) sendMut.mutate(input.trim()) }}
        >
          <label htmlFor="chat-composer" className="sr-only">Chat message</label>
          <Textarea
            id="chat-composer"
            rows={2}
            placeholder={activeSessionId ? 'Type a message... Enter to send, Shift+Enter for newline' : 'Select or create a session first'}
            value={input}
            disabled={!activeSessionId}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault()
                if (input.trim() && activeSessionId && !sendMut.isPending) sendMut.mutate(input.trim())
              }
            }}
          />
          <div className="mt-2 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
            <span>
              Mode: {(session?.mode || 'guided').charAt(0).toUpperCase() + (session?.mode || 'guided').slice(1)}.
              {activeRun ? ' Agent is running; your message will be delivered as steering.' : ' High-impact tools will ask for approval.'}
            </span>
            <Button type="submit" size="sm" disabled={!input.trim() || !activeSessionId || sendMut.isPending} data-testid="chat-send-button">Send</Button>
          </div>
        </form>
        )}
      </section>

      {contextOpen && session ? (
        <aside className="w-full shrink-0 space-y-3 overflow-y-auto rounded-lg border border-border bg-card p-3 lg:w-64" aria-label="Session context">
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold">Session context</h3>
            <Button size="sm" variant="ghost" onClick={() => setContextOpen(false)} aria-label="Close session context"><X className="h-3.5 w-3.5" aria-hidden="true" /></Button>
          </div>
          <div>
            <p className="text-xs font-medium text-muted-foreground">Open approvals ({inlineApprovals.length})</p>
          </div>
          {session.engagement_id ? (
            <>
              <div className="space-y-1">
                <p className="text-xs font-medium">Anchored / task assets</p>
                {(contextAssetsQ.data?.items || []).slice(0, 10).map((a) => (
                  <p key={a.id} className="truncate font-mono text-xs">{a.value}</p>
                ))}
              </div>
              <Link to={`/findings?task_id=${encodeURIComponent(session.engagement_id)}`} className="block text-xs underline">View task findings</Link>
            </>
          ) : (
            <p className="text-xs text-muted-foreground">Standalone session. Anchor a task to bind scope and assets.</p>
          )}
        </aside>
      ) : null}

      <Modal open={autoModalOpen} onClose={() => setAutoModalOpen(false)} title="Enable Auto mode for chat">
        <div className="space-y-3 text-sm">
          <p>Auto mode runs tools autonomously inside scope and budget caps.</p>
          <div className="flex items-center gap-2">
            <input id="chat-auto-ack" type="checkbox" checked={autoAck} onChange={(e) => setAutoAck(e.target.checked)} className="h-4 w-4" />
            <label htmlFor="chat-auto-ack">I have authorization for autonomous execution in this chat scope</label>
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setAutoModalOpen(false)}>Cancel</Button>
            <Button disabled={!autoAck} onClick={() => { patchSessionMut.mutate({ mode: 'auto', autonomy_acknowledged: true }); setAutoModalOpen(false); setAutoAck(false) }}>Enable Auto</Button>
          </div>
        </div>
      </Modal>
    </div>
  )
}
