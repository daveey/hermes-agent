/**
 * Read-only stored-transcript resume — no-owner recovery (#94724) and Kanban
 * worker transcript inspection (JSON-RPC 4132).
 *
 * The fail-closed owner ladder is correct: a session-scoped RPC whose owner
 * nobody can name must NOT ride the ambient socket. Likewise, `tui_gateway`
 * `_resume_guard` intentionally refuses `session.resume` with code 4132 for
 * Kanban worker transcripts (`source = 'kanban'`) so Desktop cannot attach a
 * second, unsupervised writer beside the dispatcher's run. In both cases the
 * stored transcript remains readable over REST without live-session routing.
 *
 * `resumeWithStoredTranscriptFallback` (and the primary `resumeSession` catch
 * path) recover into a read-only stored-transcript open when `session.resume`
 * fails with `SessionOwnerResolutionError` or JSON-RPC 4132 and the REST
 * transcript read succeeds. Every other failure keeps its existing semantics,
 * and a later successful live resume clears the `$readOnlyStoredTranscripts`
 * flag.
 *
 * A third reason a stored transcript is read-only lives here too: a cron run
 * the scheduler no longer owns but never closed (#88443). It keeps its own
 * verdict (see `$cronRunReadOnlyVerdicts` below) so a live resume cannot clear
 * it, and `isStoredTranscriptReadOnly` reports both, so every write path gets
 * one answer.
 */
import { atom } from 'nanostores'

import { useStoreSelector } from '@/lib/use-session-slice'

import type { SessionOwnerResolutionError } from './session-owner-resolution'
import { isSessionOwnerResolutionError } from './session-owner-resolution'

/** JSON-RPC 4132 — `tui_gateway` `_resume_guard` refuses to resume a Kanban
 *  worker transcript on purpose: a resumed chat would be a second, unsupervised
 *  writer beside the dispatcher-owned run. The stored transcript remains
 *  readable over REST, so Desktop opens it read-only instead of erroring. */
export const KANBAN_WORKER_RESUME_REFUSED_CODE = 4132

export interface KanbanWorkerResumeRefusalError {
  code: typeof KANBAN_WORKER_RESUME_REFUSED_CODE
  message?: string
  name?: string
}

export function isKanbanWorkerResumeRefusal(error: unknown): error is KanbanWorkerResumeRefusalError {
  return (
    Boolean(error) &&
    typeof error === 'object' &&
    (error as { code?: unknown }).code === KANBAN_WORKER_RESUME_REFUSED_CODE
  )
}

/** Stored session ids currently open as read-only stored transcripts. The
 *  composer/submit surfaces consult this to refuse writes into a session
 *  that has no routable live runtime. */
export const $readOnlyStoredTranscripts = atom<ReadonlySet<string>>(new Set())

/** A rotated worker transcript still steers the original card, never a new writer. */
export function cardIdForWorkingSession(storedSessionId: null | string | undefined): string | null {
  return storedSessionId?.match(/^card_sess_([A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*)(?:__g[0-9]+)?$/)?.[1] ?? null
}

export function useStoredTranscriptReadOnly(storedSessionId: null | string | undefined): boolean {
  const recovered = useHasReadOnlyStoredTranscript(storedSessionId)
  const cron = useStoreSelector($cronRunReadOnlyVerdicts, verdicts =>
    Boolean(storedSessionId && verdicts.get(storedSessionId.trim()))
  )

  return recovered || cron
}

export function markStoredTranscriptReadOnly(storedSessionId: string): void {
  const id = storedSessionId.trim()

  if (!id || $readOnlyStoredTranscripts.get().has(id)) {
    return
  }

  $readOnlyStoredTranscripts.set(new Set([...$readOnlyStoredTranscripts.get(), id]))
}

export function clearStoredTranscriptReadOnly(storedSessionId: string): void {
  const id = storedSessionId.trim()

  if (!id || !$readOnlyStoredTranscripts.get().has(id)) {
    return
  }

  const next = new Set($readOnlyStoredTranscripts.get())

  next.delete(id)
  $readOnlyStoredTranscripts.set(next)
}

export function hasReadOnlyStoredTranscript(storedSessionId: null | string | undefined): boolean {
  return Boolean(storedSessionId && $readOnlyStoredTranscripts.get().has(storedSessionId.trim()))
}

export function useHasReadOnlyStoredTranscript(storedSessionId: null | string | undefined): boolean {
  return useStoreSelector($readOnlyStoredTranscripts, ids => Boolean(storedSessionId && ids.has(storedSessionId.trim())))
}

export function isStoredTranscriptReadOnly(storedSessionId: null | string | undefined): boolean {
  if (!storedSessionId) {
    return false
  }

  const id = storedSessionId.trim()

  return $readOnlyStoredTranscripts.get().has(id) || isCronRunReadOnly(id)
}

/**
 * Cron run write gate (#88443), one VERDICT per run session the desktop has
 * evaluated — never a permanent latch.
 *
 * A cron run is an autonomous scheduled execution. A run whose `ended_at` is
 * NULL while the scheduler no longer owns it is a ZOMBIE (watchdog kill,
 * crash, connection drop): resuming it as a desktop chat routes the user's
 * messages into a dead `source='cron'` session. A zombie's verdict is `true`
 * (read-only); a live or closed run's is `false`.
 *
 * The verdict is RE-EVALUATED whenever fresher run data arrives — every Cron
 * surface poll and, authoritatively, right before any send
 * (`refreshCronRunWriteGate`) — so a run that looked idle during a long tool
 * call, then ticked or closed, becomes writable again. It is deliberately
 * separate from the owner-recovery set above: a successful live resume of a
 * zombie must not clear it.
 */
export const $cronRunReadOnlyVerdicts = atom<ReadonlyMap<string, boolean>>(new Map())

export function recordCronRunVerdict(storedSessionId: string, readOnly: boolean): void {
  const id = storedSessionId.trim()
  const current = $cronRunReadOnlyVerdicts.get()

  if (!id || current.get(id) === readOnly) {
    return
  }

  $cronRunReadOnlyVerdicts.set(new Map(current).set(id, readOnly))
}

export function hasCronRunVerdict(storedSessionId: null | string | undefined): boolean {
  return Boolean(storedSessionId && $cronRunReadOnlyVerdicts.get().has(storedSessionId.trim()))
}

export function isCronRunReadOnly(storedSessionId: null | string | undefined): boolean {
  return Boolean(storedSessionId && $cronRunReadOnlyVerdicts.get().get(storedSessionId.trim()) === true)
}

/** Synthetic runtime-id namespace for read-only tiles: a stored transcript
 *  opened without a live runtime still needs a state-cache key, and this
 *  prefix guarantees it can never collide with (or be mistaken for) a real
 *  gateway runtime id. */
export const READ_ONLY_RUNTIME_ID_PREFIX = 'read-only:'

export function readOnlyRuntimeIdFor(storedSessionId: string): string {
  return `${READ_ONLY_RUNTIME_ID_PREFIX}${storedSessionId}`
}

export function isReadOnlyRuntimeId(runtimeId: null | string | undefined): boolean {
  return Boolean(runtimeId?.startsWith(READ_ONLY_RUNTIME_ID_PREFIX))
}

export type StoredTranscriptResumeOutcome<TResumed, TTranscript> =
  | { mode: 'live'; resumed: TResumed }
  | {
      error: KanbanWorkerResumeRefusalError | SessionOwnerResolutionError
      mode: 'read-only'
      transcript: TTranscript
    }

/**
 * Dispatch a live resume, recovering into a read-only stored-transcript open
 * when the owner is unresolvable or the gateway refuses to resume a Kanban
 * worker transcript (JSON-RPC 4132). `fetchStoredTranscript` must be an id-only
 * stored read (REST `/api/sessions/:id/messages`) that performs NO gateway
 * routing — that is the whole point of the recovery path.
 *
 * When even the stored read fails, the ORIGINAL error is rethrown: the caller's
 * existing error UX (retry latch, stranded screen) stays authoritative and no
 * misleading transport error replaces the real diagnosis.
 */
export async function resumeWithStoredTranscriptFallback<TResumed, TTranscript>(
  storedSessionId: string,
  resume: () => Promise<TResumed>,
  fetchStoredTranscript: () => Promise<TTranscript>
): Promise<StoredTranscriptResumeOutcome<TResumed, TTranscript>> {
  try {
    const resumed = await resume()

    // A live resume proves the owner is routable again (the backfill stamped
    // the row, or a topology change resolved it) — drop the read-only latch.
    clearStoredTranscriptReadOnly(storedSessionId)

    return { mode: 'live', resumed }
  } catch (error) {
    if (!isSessionOwnerResolutionError(error) && !isKanbanWorkerResumeRefusal(error)) {
      throw error
    }

    let transcript: TTranscript

    try {
      transcript = await fetchStoredTranscript()
    } catch {
      throw error
    }

    markStoredTranscriptReadOnly(storedSessionId)

    return { error, mode: 'read-only', transcript }
  }
}
