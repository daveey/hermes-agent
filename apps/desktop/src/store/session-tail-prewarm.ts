import { getLatestSessionMessages } from '@/api/sessions'
import { toChatMessages } from '@/lib/chat-messages'
import type { SessionInfo, SessionMessagesResponse } from '@/types/hermes'

import { isActivePrimary } from './gateway'
import { $connection, $gatewayState, $selectedStoredSessionId } from './session'
import { sessionOwnerRouteFromRow } from './session-request-router'
import { $sessionStates } from './session-states'
import {
  isTranscriptTailFresh,
  saveTranscriptTail,
  transcriptTailCacheEpoch,
  type TranscriptTailScope,
  transcriptTailVersion
} from './transcript-tail-cache'

export const HOVER_PREWARM_DEBOUNCE_MS = 150
export const IDLE_PREWARM_MAX_SESSIONS = 8
export const IDLE_PREWARM_ITEM_DELAY_MS = 250
export const IDLE_PREWARM_INITIAL_DELAY_MS = 400

export type PrewarmScopeInput = TranscriptTailScope | ((session: SessionInfo) => TranscriptTailScope | undefined)

export interface SessionTailPrewarmOptions {
  activeSessionId?: null | string
  debounceMs?: number
  fetchLatestMessages?: (
    id: string,
    scope?: TranscriptTailScope,
    options?: { passive?: boolean }
  ) => Promise<SessionMessagesResponse>
  initialDelayMs?: number
  isConnected?: () => boolean
  isWarmInMemory?: (sessionId: string) => boolean
  itemDelayMs?: number
  maxSessions?: number
}

const inFlightPrewarms = new Map<string, Promise<void>>()

let foregroundResumeCount = 0
let hoverTimer: null | ReturnType<typeof setTimeout> = null
let hoverSessionId: null | string = null
let idleGeneration = 0
let idleTimer: null | ReturnType<typeof setTimeout> = null
let idleWake: (() => void) | null = null

function defaultIsConnected(): boolean {
  return $gatewayState.get() === 'open'
}

function defaultIsWarmInMemory(sessionId: string): boolean {
  for (const state of Object.values($sessionStates.get())) {
    if (state.storedSessionId === sessionId && state.messages.length > 0) {
      return true
    }
  }

  return false
}

/** Resolve the durable transcript-tail cache scope for a sidebar session row,
 *  matching `transcriptRestScope(sessionOwnerRouteFromRow(row), row, ambient)`. */
export function prewarmScopeForSession(
  session: Pick<SessionInfo, 'connection_id' | 'profile'> | null | undefined
): TranscriptTailScope | undefined {
  if (!session) {
    return undefined
  }

  const owner = sessionOwnerRouteFromRow(session)
  const ambientConnection = $connection.get()

  const ambientConnectionId =
    ambientConnection?.mode === 'remote' || (ambientConnection?.registryScoped && !isActivePrimary())
      ? ambientConnection.connectionId?.trim() || ''
      : ''

  const connectionId = owner ? owner.connectionId : session.connection_id || ambientConnectionId
  const profile = owner?.targetProfile || owner?.profile || session.profile

  return connectionId ? { connectionId, profile: profile || 'default' } : profile || undefined
}

function resolveScope(session: SessionInfo, scope?: PrewarmScopeInput): TranscriptTailScope | undefined {
  if (typeof scope === 'function') {
    return scope(session)
  }

  return scope !== undefined ? scope : prewarmScopeForSession(session)
}

function inFlightKey(sessionId: string, scope: TranscriptTailScope | undefined): string {
  return JSON.stringify([scope ?? null, sessionId])
}

/** Pause background hover/idle pre-warming while a foreground session resume is
 *  in flight so clicks never compete with speculative traffic. Returns an
 *  idempotent release callback. */
export function beginForegroundSessionResume(): () => void {
  foregroundResumeCount += 1

  if (foregroundResumeCount === 1) {
    cancelHoverPrewarm()
    cancelIdlePrewarm()
  }

  let released = false

  return () => {
    if (released) {
      return
    }

    released = true
    foregroundResumeCount = Math.max(0, foregroundResumeCount - 1)
  }
}

export function isForegroundSessionResumeInFlight(): boolean {
  return foregroundResumeCount > 0
}

/** Wrap an async foreground resume handler so background pre-warming stays
 *  paused for the full duration of the call — including warm-to-cold fallbacks
 *  and rejected promises — and always releases in `finally`. */
export function withForegroundSessionResume<TArgs extends unknown[], TResult>(
  fn: (...args: TArgs) => Promise<TResult>
): (...args: TArgs) => Promise<TResult> {
  return async (...args: TArgs) => {
    const release = beginForegroundSessionResume()

    try {
      return await fn(...args)
    } finally {
      release()
    }
  }
}

function shouldSkipPrewarm(
  session: SessionInfo,
  scope: TranscriptTailScope | undefined,
  version: string | undefined,
  opts?: SessionTailPrewarmOptions
): boolean {
  const id = (session.id ?? '').trim()

  if (!id || !scope || session.message_count === 0) {
    return true
  }

  const isConnected = opts?.isConnected ?? defaultIsConnected

  if (!isConnected() || isForegroundSessionResumeInFlight()) {
    return true
  }

  const activeId = opts?.activeSessionId !== undefined ? opts.activeSessionId : $selectedStoredSessionId.get()

  if (activeId && activeId === id) {
    return true
  }

  const isWarm = opts?.isWarmInMemory ?? defaultIsWarmInMemory

  if (isWarm(id)) {
    return true
  }

  if (version && isTranscriptTailFresh(id, scope, version)) {
    return true
  }

  return false
}

/** Fetch and persist a session's transcript tail using `{ passive: true }`.
 *  Returns true when a network request was issued, false when skipped or
 *  deduplicated against an in-flight pre-warm. Errors are swallowed silently. */
export async function prewarmSessionTail(
  session: SessionInfo,
  scope?: TranscriptTailScope,
  opts?: SessionTailPrewarmOptions
): Promise<boolean> {
  const resolvedScope = scope !== undefined ? scope : prewarmScopeForSession(session)
  const version = transcriptTailVersion(session)

  if (shouldSkipPrewarm(session, resolvedScope, version, opts)) {
    return false
  }

  const id = session.id.trim()
  const key = inFlightKey(id, resolvedScope)

  if (inFlightPrewarms.has(key)) {
    return false
  }

  const fetchLatest = opts?.fetchLatestMessages ?? getLatestSessionMessages
  const epoch = transcriptTailCacheEpoch()

  // Defer via Promise.resolve().then(...) so `inFlightPrewarms.set(key, task)`
  // always executes before `fetchLatest(...)` and before `finally` deletes the
  // key — even when `fetchLatest` throws synchronously.
  const task = Promise.resolve().then(async () => {
    try {
      const response = await fetchLatest(id, resolvedScope, { passive: true })

      if (transcriptTailCacheEpoch() !== epoch) {
        return
      }

      if (!response || !Array.isArray(response.messages) || response.messages.length === 0) {
        return
      }

      if (response.session_id && response.session_id !== id) {
        return
      }

      const chatMessages = toChatMessages(response.messages)

      if (chatMessages.length > 0 && transcriptTailCacheEpoch() === epoch) {
        saveTranscriptTail(id, chatMessages, resolvedScope, version ? { version } : undefined)
      }
    } catch {
      // Best-effort speculative warm: never toast, throw, or log noise.
    } finally {
      inFlightPrewarms.delete(key)
    }
  })

  inFlightPrewarms.set(key, task)
  await task

  return true
}

export function cancelHoverPrewarm(sessionId?: string): void {
  if (sessionId !== undefined && hoverSessionId !== sessionId) {
    return
  }

  if (hoverTimer !== null) {
    clearTimeout(hoverTimer)
    hoverTimer = null
  }

  hoverSessionId = null
}

/** Debounced hover/focus prefetch for a sidebar session row. Cancels any
 *  previous hover timer and skips immediately when disconnected, resuming,
 *  active, warm in memory, empty, or already fresh in localStorage. */
export function scheduleHoverPrewarm(
  session: SessionInfo,
  scope?: TranscriptTailScope,
  opts?: SessionTailPrewarmOptions
): () => void {
  cancelHoverPrewarm()

  const resolvedScope = scope !== undefined ? scope : prewarmScopeForSession(session)
  const version = transcriptTailVersion(session)

  if (shouldSkipPrewarm(session, resolvedScope, version, opts)) {
    return () => undefined
  }

  const id = session.id.trim()
  const debounceMs = Math.max(0, opts?.debounceMs ?? HOVER_PREWARM_DEBOUNCE_MS)

  hoverSessionId = id
  hoverTimer = setTimeout(() => {
    hoverTimer = null
    hoverSessionId = null
    void prewarmSessionTail(session, resolvedScope, opts)
  }, debounceMs)

  return () => cancelHoverPrewarm(id)
}

function clearIdleTimer(): void {
  if (idleTimer !== null) {
    clearTimeout(idleTimer)
    idleTimer = null
  }

  if (idleWake) {
    const wake = idleWake
    idleWake = null
    wake()
  }
}

function sleepIdle(ms: number, generation: number): Promise<boolean> {
  if (ms <= 0) {
    return Promise.resolve(generation === idleGeneration)
  }

  return new Promise(resolve => {
    clearIdleTimer()

    if (generation !== idleGeneration) {
      resolve(false)

      return
    }

    idleWake = () => resolve(false)
    idleTimer = setTimeout(() => {
      idleTimer = null
      idleWake = null
      resolve(generation === idleGeneration)
    }, ms)
  })
}

export function cancelIdlePrewarm(): void {
  idleGeneration += 1
  clearIdleTimer()
}

/** Bounded, strictly serial (concurrency = 1) idle pre-warm for the top visible
 *  sidebar sessions. Skips active, warm-in-memory, empty, and already-fresh
 *  sessions without waiting, paces network fetches gently, and aborts cleanly
 *  if the gateway disconnects or a foreground session click starts. */
export function scheduleIdlePrewarm(
  sessions: readonly SessionInfo[],
  scope?: PrewarmScopeInput,
  opts?: SessionTailPrewarmOptions
): () => void {
  cancelIdlePrewarm()

  const maxSessions = Math.max(0, opts?.maxSessions ?? IDLE_PREWARM_MAX_SESSIONS)
  const candidates = sessions.slice(0, maxSessions)
  const isConnected = opts?.isConnected ?? defaultIsConnected

  if (candidates.length === 0 || !isConnected() || isForegroundSessionResumeInFlight()) {
    return () => undefined
  }

  const generation = idleGeneration
  const initialDelayMs = Math.max(0, opts?.initialDelayMs ?? IDLE_PREWARM_INITIAL_DELAY_MS)
  const itemDelayMs = Math.max(0, opts?.itemDelayMs ?? IDLE_PREWARM_ITEM_DELAY_MS)

  const run = async () => {
    const ready = await sleepIdle(initialDelayMs, generation)

    if (!ready) {
      return
    }

    for (let index = 0; index < candidates.length; index += 1) {
      if (generation !== idleGeneration || !isConnected() || isForegroundSessionResumeInFlight()) {
        return
      }

      const session = candidates[index]
      const resolvedScope = resolveScope(session, scope)
      const fetched = await prewarmSessionTail(session, resolvedScope, opts)

      if (generation !== idleGeneration) {
        return
      }

      if (fetched && index < candidates.length - 1) {
        const cont = await sleepIdle(itemDelayMs, generation)

        if (!cont) {
          return
        }
      }
    }
  }

  void run()

  return () => {
    if (generation === idleGeneration) {
      cancelIdlePrewarm()
    }
  }
}

export function resetSessionTailPrewarmForTests(): void {
  cancelHoverPrewarm()
  cancelIdlePrewarm()
  inFlightPrewarms.clear()
  foregroundResumeCount = 0
}
