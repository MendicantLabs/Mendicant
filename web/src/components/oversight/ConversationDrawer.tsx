import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Send, X } from 'lucide-react'
import { Link } from 'react-router-dom'
import { apiGet, apiSend } from '@/api/client'
import { SafeMarkdown } from '@/components/SafeMarkdown'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/controls'
import { LabeledFields } from './LabeledFields'
import type {
  DeliveryStatus,
  OversightAgent,
  OversightConversation,
  OversightConversationHistory,
  OversightMessage,
  OversightMessageSendResponse,
} from './types'
import {
  displayTimestamp,
  oversightBasePath,
  oversightDraftKey,
  readDraft,
  roleLabel,
  unwrapConversation,
  validConversationHistory,
  writeDraft,
} from './utils'

const DELIVERY_LABELS: Record<DeliveryStatus, string> = {
  processing: 'Processing',
  delivered: 'Delivered',
  failed: 'Failed',
  recorded: 'Recorded',
  queued: 'Queued',
  consumed: 'Consumed',
  answered: 'Answered',
  expired: 'Expired',
}

function DeliveryBadge({ status }: { status: DeliveryStatus }) {
  const tone = status === 'failed' || status === 'expired'
    ? 'border-red-700 text-red-800 dark:text-red-200'
    : status === 'processing' || status === 'queued' || status === 'consumed'
      ? 'border-amber-700 text-amber-800 dark:text-amber-200'
      : status === 'delivered' || status === 'answered'
        ? 'border-teal-700 text-teal-800 dark:text-teal-200'
        : 'border-border text-muted-foreground'
  return <Badge variant="outline" className={`font-mono text-[9px] uppercase tracking-wider ${tone}`}>{DELIVERY_LABELS[status]}</Badge>
}

function messageLabel(message: OversightMessage): string {
  if (message.kind === 'operator_message' || message.role === 'user') return 'Operator message'
  if (message.kind === 'generated_status') return 'Generated status explanation'
  if (message.kind === 'direct_response') return 'Direct assistant response'
  if (message.kind === 'worker_directive_response') return 'Worker directive response'
  if (message.kind === 'historical_record' || message.record_type === 'historical_record') return 'Historical record'
  return message.role === 'assistant' ? 'Assistant response' : 'System record'
}

function sourceHref(taskId: string, source: unknown): string | null {
  if (!source || typeof source !== 'object') return null
  const record = source as { record_type?: unknown; record_id?: unknown }
  const type = typeof record.record_type === 'string' ? record.record_type : ''
  const id = typeof record.record_id === 'string' ? record.record_id : ''
  if (!id) return null
  if (type === 'finding') return `/findings?task_id=${encodeURIComponent(taskId)}&expand=${encodeURIComponent(id)}`
  if (type === 'tool_approval') return `/approvals?task_id=${encodeURIComponent(taskId)}&approval=${encodeURIComponent(id)}`
  if (type === 'finding_retest') return `/tasks/${encodeURIComponent(taskId)}?tab=agents&agent=${encodeURIComponent(`retester:${id}`)}`
  if (type === 'worker_runtime' && id.startsWith(`${taskId}:`)) {
    return `/tasks/${encodeURIComponent(taskId)}?tab=agents&agent=${encodeURIComponent(`worker:${id.slice(taskId.length + 1)}`)}`
  }
  return null
}

function MessageView({ taskId, message }: { taskId: string; message: OversightMessage }) {
  const operator = message.role === 'user' || message.kind === 'operator_message'
  const provenance = message.provenance
  const sourceCount = provenance?.sources?.length || 0
  return (
    <article
      aria-label={messageLabel(message)}
      className={operator
        ? 'ml-5 border-r-2 border-r-teal-700 bg-teal-50/60 py-3 pl-3 pr-4 dark:bg-teal-950/20'
        : 'mr-2 border-l-2 border-l-border py-3 pl-3'}
    >
      <div className="flex flex-wrap items-center gap-2">
        <h4 className="font-mono text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">{messageLabel(message)}</h4>
        <DeliveryBadge status={message.delivery_status} />
        {message.record_type === 'historical_record' && message.kind !== 'historical_record' ? (
          <span className="font-mono text-[9px] uppercase tracking-wider text-muted-foreground">Historical record</span>
        ) : null}
      </div>
      <div className="mt-2">
        {message.role === 'assistant'
          ? <SafeMarkdown text={message.content} />
          : <p className="whitespace-pre-wrap break-words text-sm leading-relaxed">{message.content}</p>}
      </div>
      {message.delivery_status === 'failed' || message.status_detail ? (
        <p role="alert" className="mt-2 text-xs text-red-800 dark:text-red-200">
          {message.status_detail ? `Delivery detail: ${message.status_detail.replace(/_/g, ' ')}` : 'Delivery failed. No response was recorded.'}
        </p>
      ) : null}
      {provenance && (provenance.snapshot_at || sourceCount > 0) ? (
        <details className="mt-3 border-t border-border/70 pt-2">
          <summary className="min-h-11 cursor-pointer rounded-sm py-2 font-mono text-[10px] font-semibold uppercase tracking-wider text-teal-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring dark:text-teal-200 sm:min-h-9">
            Provenance and sources{sourceCount ? ` (${sourceCount})` : ''}
          </summary>
          <div className="mt-2 space-y-3 text-xs">
            <div>
              <p className="font-mono text-[10px] uppercase tracking-wider text-muted-foreground">Grounding snapshot</p>
              <p className="mt-1">{provenance.snapshot_at ? <time dateTime={provenance.snapshot_at}>{displayTimestamp(provenance.snapshot_at)}</time> : 'Not recorded'}</p>
              {provenance.directive_id || provenance.incarnation_id ? (
                <div className="mt-2 break-all">
                  <LabeledFields value={{ directive_id: provenance.directive_id, incarnation_id: provenance.incarnation_id }} />
                </div>
              ) : null}
            </div>
            {sourceCount ? (
              <div>
                <p className="mb-2 font-mono text-[10px] uppercase tracking-wider text-muted-foreground">Recorded sources</p>
                <div className="space-y-3">
                  {provenance.sources?.map((source, index) => {
                    const href = sourceHref(taskId, source)
                    return (
                      <section key={index} aria-label={`Source ${index + 1}`} className="border-l border-teal-700/40 pl-3">
                        <h5 className="mb-1 font-mono text-[10px] font-semibold uppercase tracking-wider">Source {index + 1}</h5>
                        <LabeledFields value={source} />
                        {href ? <Link to={href} className="mt-2 inline-block min-h-11 underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:min-h-9">Open linked record</Link> : null}
                      </section>
                    )
                  })}
                </div>
              </div>
            ) : <p className="text-muted-foreground">No individual sources were supplied.</p>}
          </div>
        </details>
      ) : null}
      <p className="mt-2 text-[10px] text-muted-foreground">
        Recorded <time dateTime={message.created_at}>{displayTimestamp(message.created_at)}</time>
      </p>
    </article>
  )
}

function mergeMessages(current: OversightMessage[], incoming: OversightMessage[]): OversightMessage[] {
  const merged = [...current]
  const positions = new Map(merged.map((message, index) => [String(message.id), index]))
  for (const message of incoming) {
    const position = positions.get(String(message.id))
    if (position === undefined) {
      positions.set(String(message.id), merged.length)
      merged.push(message)
    } else {
      merged[position] = message
    }
  }
  return merged.sort((left, right) => {
    const numeric = Number(left.id) - Number(right.id)
    return Number.isFinite(numeric) && numeric !== 0 ? numeric : String(left.id).localeCompare(String(right.id))
  })
}

interface ConversationDrawerProps {
  taskId: string
  agent: OversightAgent
  drawerId: string
  onClose?: () => void
  readOnly?: boolean
  presentation?: 'drawer' | 'central'
  activitySlot?: ReactNode
}

export function ConversationDrawer({ taskId, agent, drawerId, onClose, readOnly = false, presentation = 'drawer', activitySlot }: ConversationDrawerProps) {
  const central = presentation === 'central'
  const qc = useQueryClient()
  const storageKey = oversightDraftKey(taskId, agent.role, agent.subject_id)
  const [draft, setDraft] = useState(() => readDraft(storageKey))
  const [sendError, setSendError] = useState<string | null>(null)
  const [retryContent, setRetryContent] = useState<string | null>(null)
  const [olderMessages, setOlderMessages] = useState<OversightMessage[]>([])
  const [olderCursor, setOlderCursor] = useState<number | null | undefined>(undefined)
  const [olderHasMore, setOlderHasMore] = useState<boolean | undefined>(undefined)
  const [loadingOlder, setLoadingOlder] = useState(false)
  const [olderError, setOlderError] = useState<string | null>(null)
  const drawerRef = useRef<HTMLElement | null>(null)
  const closeRef = useRef<HTMLButtonElement | null>(null)
  const logRef = useRef<HTMLDivElement | null>(null)
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose

  const conversationQ = useQuery({
    queryKey: ['oversight', 'conversation', taskId, agent.role, agent.subject_id, readOnly],
    queryFn: async ({ signal }) => {
      const response = readOnly
        ? await apiGet<OversightConversation | { conversation: OversightConversation }>(
            `${oversightBasePath(taskId)}/conversations?role=${encodeURIComponent(agent.role)}&subject_id=${encodeURIComponent(agent.subject_id)}`,
            signal,
          )
        : await apiSend<OversightConversation | { conversation: OversightConversation }>(
            'POST',
            `${oversightBasePath(taskId)}/conversations`,
            { role: agent.role, subject_id: agent.subject_id },
          )
      return unwrapConversation(response)
    },
    staleTime: Infinity,
  })
  const conversation = conversationQ.data
  const conversationId = conversation?.id
  const messagesKey = ['oversight', 'messages', taskId, String(conversationId)] as const
  const messagesQ = useQuery({
    queryKey: messagesKey,
    enabled: conversationId !== undefined,
    queryFn: async ({ signal }) => validConversationHistory(await apiGet<OversightConversationHistory>(
      `${oversightBasePath(taskId)}/conversations/${encodeURIComponent(String(conversationId))}`,
      signal,
    )),
    refetchInterval: 5000,
  })
  const messages = useMemo(
    () => mergeMessages(olderMessages, messagesQ.data?.messages || []),
    [messagesQ.data?.messages, olderMessages],
  )
  const mode = messagesQ.data?.conversation.conversation_mode || agent.conversation_mode || conversation?.conversation_mode
  const currentIncarnation = agent.incarnation_id !== undefined
    ? agent.incarnation_id
    : messagesQ.data?.conversation.participant_incarnation_id ?? conversation?.participant_incarnation_id
  const retestSessionId = agent.role === 'retester' && typeof agent.current_state.session_id === 'string'
    ? agent.current_state.session_id
    : null
  const showOlder = olderHasMore ?? messagesQ.data?.has_more ?? false

  useEffect(() => {
    if (!readOnly) writeDraft(storageKey, draft)
  }, [draft, readOnly, storageKey])

  useEffect(() => {
    if (central) return
    const timer = window.setTimeout(() => closeRef.current?.focus(), 0)
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        event.stopPropagation()
        onCloseRef.current?.()
        return
      }
      if (event.key !== 'Tab') return
      const focusable = Array.from(drawerRef.current?.querySelectorAll<HTMLElement>(
        'button:not([disabled]), summary, a[href], textarea:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])',
      ) || []).filter((element) => element.offsetParent !== null || element === closeRef.current)
      if (!focusable.length) return
      const first = focusable[0]
      const last = focusable[focusable.length - 1]
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault()
        last.focus()
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault()
        first.focus()
      }
    }
    document.addEventListener('keydown', onKeyDown)
    return () => {
      window.clearTimeout(timer)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [central])

  const latestMessageId = messagesQ.data?.messages.length
    ? String(messagesQ.data.messages[messagesQ.data.messages.length - 1].id)
    : ''
  useEffect(() => {
    if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight
  }, [latestMessageId])

  const loadOlder = async () => {
    if (loadingOlder || conversationId === undefined) return
    const cursor = olderCursor !== undefined ? olderCursor : messagesQ.data?.next_before_id
    if (!cursor) return
    setLoadingOlder(true)
    setOlderError(null)
    try {
      const response = validConversationHistory(await apiGet<OversightConversationHistory>(
        `${oversightBasePath(taskId)}/conversations/${encodeURIComponent(String(conversationId))}?before_id=${encodeURIComponent(String(cursor))}&limit=50`,
      ))
      setOlderMessages((current) => mergeMessages(current, response.messages))
      setOlderHasMore(Boolean(response.has_more))
      setOlderCursor(response.next_before_id ?? null)
    } catch (error) {
      setOlderError(error instanceof Error ? error.message : 'Older messages could not be loaded.')
    } finally {
      setLoadingOlder(false)
    }
  }

  const sendMutation = useMutation({
    mutationFn: (content: string) => apiSend<OversightMessageSendResponse>(
      'POST',
      `${oversightBasePath(taskId)}/conversations/${encodeURIComponent(String(conversationId))}/messages`,
      { content, expected_mode: mode },
    ),
    onSuccess: (response, content) => {
      const history = validConversationHistory(response)
      const current = qc.getQueryData<OversightConversationHistory>(messagesKey)?.messages || []
      const extra = [response.operator_message, response.assistant_message].filter((message): message is OversightMessage => Boolean(message))
      const merged = mergeMessages(mergeMessages(current, history.messages), extra)
      qc.setQueryData<OversightConversationHistory>(messagesKey, { ...history, messages: merged })
      setDraft('')
      setRetryContent(null)
      const responseError = typeof response.error === 'string' ? response.error : response.error?.message
      if (response.delivery_status === 'failed' || responseError) {
        setSendError(responseError || 'The oversight response failed. Your operator message remains in the recorded history.')
        setRetryContent(content)
      } else {
        setSendError(null)
      }
      void messagesQ.refetch()
    },
    onError: (error, content) => {
      setSendError(error instanceof Error ? error.message : 'The message could not be sent. Your draft has been preserved.')
      setRetryContent(content)
    },
  })

  const send = (content: string) => {
    const clean = content.trim()
    if (readOnly || !clean || sendMutation.isPending || conversationId === undefined) return
    setSendError(null)
    sendMutation.mutate(clean)
  }
  const lastUserMessage = [...messages].reverse().find((message) => message.role === 'user' || message.kind === 'operator_message')
  const hasFailedDelivery = messages.some((message) => message.delivery_status === 'failed')
  const visibleRetry = retryContent || (hasFailedDelivery ? lastUserMessage?.content : null)

  return (
    <>
      {!central ? <button
        type="button"
        tabIndex={-1}
        aria-label="Close conversation overlay"
        className="fixed inset-0 z-40 cursor-default bg-black/50 xl:hidden"
        onClick={onClose}
      /> : null}
      <aside
        ref={drawerRef}
        id={drawerId}
        role={central ? 'region' : 'dialog'}
        aria-modal={central ? undefined : true}
        aria-labelledby={`${drawerId}-title`}
        tabIndex={-1}
        data-testid={central ? 'central-conversation' : undefined}
        className={central
          ? 'flex h-[clamp(34rem,calc(100dvh-18rem),64rem)] min-h-0 w-full flex-col bg-background focus:outline-none'
          : 'fixed inset-y-0 right-0 z-50 flex h-dvh w-full max-w-md flex-col border-l border-border bg-background shadow-xl focus:outline-none motion-safe:transition-[width] motion-safe:duration-200 motion-reduce:transition-none xl:sticky xl:top-0 xl:z-10 xl:h-[calc(100vh-5rem)] xl:w-auto xl:max-w-none xl:shadow-none'}
      >
        <header className={central ? 'border-b border-border bg-card p-3' : 'border-b border-border p-4'}>
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0">
              <p className="font-mono text-[10px] font-semibold uppercase tracking-[0.18em] text-cyan-700 dark:text-cyan-300">{central ? 'Central conversation' : 'Oversight channel'}</p>
              <h3 id={`${drawerId}-title`} className="mt-1 break-words text-base font-semibold">{conversation?.title || agent.display_name}</h3>
              <p className="mt-1 text-xs text-muted-foreground">{roleLabel(agent.role)} · {agent.subject_id}</p>
            </div>
            {!central ? <Button ref={closeRef} variant="ghost" size="icon" className="min-h-11 min-w-11 shrink-0" onClick={onClose} aria-label="Close conversation">
              <X className="h-5 w-5" aria-hidden="true" />
            </Button> : null}
          </div>
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <Badge variant={mode === 'direct' || mode === 'directive' ? 'default' : 'secondary'} className="font-mono text-[10px] uppercase tracking-wider">
              {readOnly ? 'Historical read-only' : mode === 'direct' ? 'Direct assistant' : mode === 'directive' ? 'Worker directive' : 'Read-only status'}
            </Badge>
            {sendMutation.isPending ? <DeliveryBadge status="processing" /> : null}
          </div>
          {central ? <details className="mt-2 text-xs text-muted-foreground">
            <summary className="min-h-11 cursor-pointer py-2 font-mono text-[10px] uppercase tracking-wider focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:min-h-9">Channel behavior and provenance</summary>
            <p className="max-w-3xl pb-2 leading-relaxed">
              {readOnly
                ? 'Historical oversight is read-only. This thread is loaded without creating a conversation, and recorded messages remain available without send or retry actions.'
                : mode === 'direct'
                  ? 'Direct mode provides recorded, bidirectional assistant messaging for the report writer or coordinator. Delivery labels show the stored result; no agent action is implied.'
                  : mode === 'directive'
                    ? 'Draft guidance is recorded without starting execution. Running or paused workers queue directives for their exact incarnation; queued is not consumed or answered.'
                    : 'Read-only mode: generated answers use recorded activity, status and evidence. Messages never reach the executing agent.'}
            </p>
          </details> : <p className="mt-3 text-xs leading-relaxed text-muted-foreground">
            {readOnly
              ? 'Historical oversight is read-only. This thread is loaded without creating a conversation, and recorded messages remain available without send or retry actions.'
              : mode === 'direct'
                ? 'Direct mode provides recorded, bidirectional assistant messaging for the report writer or coordinator. Delivery labels show the stored result; no agent action is implied.'
                : mode === 'directive'
                  ? 'Draft guidance is recorded without starting execution. Running or paused workers queue directives for their exact incarnation; queued is not consumed or answered.'
                  : 'Read-only mode: generated answers use recorded activity, status and evidence. Messages never reach the executing agent.'}
          </p>}
          {currentIncarnation ? (
            <p className="mt-2 break-all font-mono text-[10px] text-muted-foreground">
              Incarnation {currentIncarnation}
            </p>
          ) : null}
          {retestSessionId ? (
            <Link to={`/tasks/${encodeURIComponent(taskId)}?chat=open&session=${encodeURIComponent(retestSessionId)}`} className="mt-2 inline-block min-h-11 text-xs underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:min-h-9">
              Open original read-only retest transcript
            </Link>
          ) : null}
        </header>

        {activitySlot}

        <div ref={logRef} className="min-h-0 flex-1 overflow-y-auto p-4 sm:px-5" role="log" aria-live="polite" aria-label={`Conversation with ${agent.display_name}`}>
          {conversationQ.isLoading ? (
            <div role="status" className="py-10 text-center text-sm text-muted-foreground">Opening persistent conversation…</div>
          ) : conversationQ.isError ? (
            <div role="alert" className="py-6 text-sm">
              <p className="font-medium">Conversation unavailable</p>
              <p className="mt-1 text-xs text-muted-foreground">{conversationQ.error instanceof Error ? conversationQ.error.message : 'The participant conversation could not be opened.'}</p>
              <Button variant="outline" size="sm" className="mt-3 min-h-11 sm:min-h-9" onClick={() => void conversationQ.refetch()}>Retry conversation</Button>
            </div>
          ) : messagesQ.isLoading ? (
            <div role="status" className="py-10 text-center text-sm text-muted-foreground">Loading recorded messages…</div>
          ) : messagesQ.isError && !messagesQ.data ? (
            <div role="alert" className="py-6 text-sm">
              <p className="font-medium">Message history unavailable</p>
              <p className="mt-1 text-xs text-muted-foreground">{messagesQ.error instanceof Error ? messagesQ.error.message : 'The recorded messages could not be loaded.'}</p>
              <Button variant="outline" size="sm" className="mt-3 min-h-11 sm:min-h-9" onClick={() => void messagesQ.refetch()}>Retry messages</Button>
            </div>
          ) : (
            <div className={central ? 'mx-auto w-full max-w-[80ch] space-y-4' : 'space-y-4'}>
              {showOlder ? (
                <Button type="button" variant="outline" size="sm" className="min-h-11 w-full sm:min-h-9" disabled={loadingOlder} onClick={() => void loadOlder()}>
                  {loadingOlder ? 'Loading older messages…' : 'Load older messages'}
                </Button>
              ) : null}
              {olderError ? (
                <div role="alert" className="border-l-2 border-red-600 pl-3 text-xs">
                  {olderError} <button type="button" className="min-h-11 underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" onClick={() => void loadOlder()}>Retry older messages</button>
                </div>
              ) : null}
              {messagesQ.isError ? (
                <div role="alert" className="border-l-2 border-amber-600 pl-3 text-xs">
                  Latest refresh failed; showing the last recorded history. <button type="button" className="min-h-11 underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" onClick={() => void messagesQ.refetch()}>Retry refresh</button>
                </div>
              ) : null}
              {messages.length === 0 ? (
                <div className="py-10 text-center">
                  <p className="text-sm font-medium">No messages in this thread</p>
                  <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{readOnly ? 'No recorded messages exist in this historical thread.' : <>Start a {mode === 'direct' ? 'direct assistant exchange' : mode === 'directive' ? 'durable worker directive' : 'record-grounded status request'}. This participant has a separate persistent thread.</>}</p>
                </div>
              ) : messages.map((message) => <MessageView key={String(message.id)} taskId={taskId} message={message} />)}
              {sendMutation.isPending ? (
                <p role="status" className="border-l-2 border-amber-600 pl-3 text-xs font-medium">Processing message and waiting for a recorded delivery result…</p>
              ) : null}
            </div>
          )}
        </div>

        <footer className={central ? 'border-t border-border bg-card p-3 sm:px-5' : 'border-t border-border bg-card p-4'}>
          {readOnly ? <p className="text-xs text-muted-foreground" data-testid="conversation-historical-state">Historical conversation. Send and retry are unavailable.</p> : <>
          {sendError ? (
            <div role="alert" className="mb-3 border-l-2 border-red-600 pl-3 text-xs text-red-800 dark:text-red-200">
              <p>{sendError}</p>
            </div>
          ) : null}
          {visibleRetry && !sendMutation.isPending ? (
            <Button variant="outline" size="sm" className="mb-3 min-h-11 w-full sm:min-h-9" onClick={() => send(visibleRetry)}>Retry failed message</Button>
          ) : null}
          <form onSubmit={(event) => { event.preventDefault(); send(draft) }}>
            <label htmlFor={`${drawerId}-message`} className="mb-1.5 block font-mono text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
              {mode === 'direct' ? 'Message assistant' : mode === 'directive' ? 'Message worker' : 'Ask about recorded status'}
            </label>
            <Textarea
              id={`${drawerId}-message`}
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              disabled={!conversation || sendMutation.isPending}
              maxLength={4000}
              rows={3}
              placeholder={mode === 'direct' ? 'Discuss a report or coordination record…' : mode === 'directive' ? 'Record durable guidance for this worker…' : 'Ask about saved activity, evidence or blockers…'}
              className="min-h-24 text-sm"
              onKeyDown={(event) => {
                if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
                  event.preventDefault()
                  event.currentTarget.form?.requestSubmit()
                }
              }}
            />
            <div className="mt-2 flex items-center justify-between gap-3">
              <span className="text-[10px] text-muted-foreground">Draft saved on this device · Ctrl/⌘ Enter to send</span>
              <Button type="submit" size="sm" className="min-h-11 shrink-0 sm:min-h-9" disabled={!conversation || !draft.trim() || sendMutation.isPending}>
                <Send className="mr-2 h-4 w-4" aria-hidden="true" />
                {sendMutation.isPending ? 'Processing' : mode === 'directive' ? 'Send directive' : 'Send message'}
              </Button>
            </div>
          </form>
          </>}
        </footer>
      </aside>
    </>
  )
}
