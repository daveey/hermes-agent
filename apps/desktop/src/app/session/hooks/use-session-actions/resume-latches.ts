import { atom } from 'nanostores'

import { clearNotifications, dismissNotification, notifyError } from '@/store/notifications'
import { setResumeExhaustedSessionId, setResumeFailedSessionId, setResumeReattachSessionId } from '@/store/session'
import { $sessionTiles, closeSessionTile } from '@/store/session-states'

export interface ResumeAttemptOptions {
  authoritativeSnapshot?: boolean
  // use-resume-reattach's quiet retry of a chat that already shows its history.
  reattach?: boolean
}

/**
 * A fresh resume attempt (route change, retry, reconnect, reselect) retires
 * every latch an earlier attempt armed for the session: the self-heals in
 * use-route-resume / use-resume-reattach must stop treating it as stranded or
 * detached, and the chat view drops the exhausted error for the loader. This
 * attempt re-arms the one that matches how it ends.
 */
export function clearResumeLatches(storedSessionId: string): void {
  // A session is EITHER the main thread OR a tile — never both. openSessionTile
  // enforces this from the tile side (it refuses to tile the selected session);
  // this enforces it from the main side. Loading an existing session into main
  // (cold-start restore, a pasted/⌘K route, a notification jump) while it's also
  // an open tile would paint the same transcript twice — the workspace pane from
  // the route and the tile pane in parallel, both fighting one runtime. Drop the
  // now-redundant tile so main owns it. Runs before the async awaits below (and
  // before the selection listener homes focus) so the tile is gone the same tick
  // the route takes over; the warm cache/runtime binding survives for main to reuse.
  if ($sessionTiles.get().some(t => t.storedSessionId === storedSessionId)) {
    closeSessionTile(storedSessionId)
  }

  const retire = (current: null | string) => (current === storedSessionId ? null : current)

  setResumeFailedSessionId(retire)
  setResumeExhaustedSessionId(retire)
  setResumeReattachSessionId(retire)
}

// One backoff for both resume self-heals (use-route-resume's stranded retry and
// use-resume-reattach's quiet re-attach): capped so a dead backend never hot-loops.
export const MAX_RESUME_RETRIES = 4
const RESUME_RETRY_BASE_MS = 1_000
const RESUME_RETRY_MAX_MS = 8_000

export function resumeRetryDelayMs(attempt: number): number {
  return Math.min(RESUME_RETRY_MAX_MS, RESUME_RETRY_BASE_MS * 2 ** attempt)
}

export interface ResumeReconnectState {
  sessionId: string
  attempt: number
  attempting: boolean
  retryAt: number | null
}

// Transient outages never become the terminal, transcript-covering error.
// Keep the incident alive across attempts so the inline notice does not flash.
export const $resumeReconnect = atom<ResumeReconnectState | null>(null)

export function isTransientResumeError(error: unknown): boolean {
  if (!error || typeof error !== 'object') {
    return typeof error === 'string' && /storage_unavailable|ECONNREFUSED|timed?\s*out|timeout/i.test(error)
  }

  const value = error as { code?: unknown; status?: unknown; message?: unknown; cause?: unknown; data?: unknown }

  // A refusal remains permanent even if its explanatory text mentions an
  // earlier timeout. Never turn auth, missing-session or worker guards into
  // an endless transport retry.
  if ([400, 401, 403, 404, 4132, -32601, -32602].includes(Number(value.status ?? value.code))) {
    return false
  }

  let data = ''

  try {
    data = JSON.stringify(value.data ?? null)
  } catch {
    // Error metadata is not necessarily JSON-serializable.
  }

  const description = [value.code, value.status, value.message, data].join(' ')

  return (
    /storage_unavailable|ECONNREFUSED|ECONNRESET|ETIMEDOUT|ENETUNREACH|EHOSTUNREACH|timed?\s*out|timeout|failed to fetch|fetch failed|network error|networkerror|could not connect to hermes gateway|socket is not open|gateway.*(?:closed|disconnected|not connected)|connection.*(?:closed|refused|lost)|\b(?:408|429|502|503|504)\b/i.test(
      description
    ) ||
    (value.cause !== undefined && value.cause !== error && isTransientResumeError(value.cause))
  )
}

export function reconnectResumeFailed(sessionId: string): void {
  const previous = $resumeReconnect.get()
  const attempt = previous?.sessionId === sessionId ? previous.attempt + 1 : 0

  setResumeFailedSessionId(current => (current === sessionId ? null : current))
  setResumeExhaustedSessionId(current => (current === sessionId ? null : current))
  setResumeReattachSessionId(sessionId)
  dismissNotification(resumeFailedToastId(sessionId))
  $resumeReconnect.set({ sessionId, attempt, attempting: false, retryAt: Date.now() + resumeRetryDelayMs(attempt) })
}

/** Missing history is recoverable during storage outages, never an empty success. */
export function latchMissingResumeTranscript(sessionId: string, error: unknown, discardProvisional: () => void): void {
  if (isTransientResumeError(error)) {
    reconnectResumeFailed(sessionId)

    return
  }

  discardProvisional()
  setResumeFailedSessionId(sessionId)
}

export const resumeFailedToastId = (storedSessionId: string) => `resume-failed:${storedSessionId}`

/**
 * Opening a chat drops the toasts of the one before it. A re-attach retry
 * stays on the same chat and reruns up to four times; wiping every toast in
 * the app on each run would dismiss whatever else the user is reading.
 */
export function clearResumeToasts(options: ResumeAttemptOptions | undefined): void {
  if (!options?.reattach) {
    clearNotifications()
  }
}

/**
 * One "Resume failed" toast per incident, counted once. The first failure
 * shows it under a stable id; a re-attach retry is the same incident, so its
 * failure leaves that toast as it is instead of showing (and counting) it
 * again. use-resume-reattach dismisses it once a runtime binds.
 */
export function notifyResumeFailed(
  error: unknown,
  fallback: string,
  storedSessionId: string,
  options: ResumeAttemptOptions | undefined
): void {
  if (!options?.reattach) {
    notifyError(error, fallback, { id: resumeFailedToastId(storedSessionId) })
  }
}
