import { JsonRpcGatewayError } from '@hermes/shared'

import { translateNow } from '@/i18n'
import { haltQueuedPromptDrain } from '@/store/composer-queue'
import { notify, notifyError } from '@/store/notifications'

import {
  adoptPreparedSubmission,
  isLegacyUnconfirmed,
  isPreparedEntryUncertain,
  type PreparedSubmission,
  readPreparedSubmission,
  removePreparedSubmission,
  writePreparedSubmission
} from './prepared-submissions'
import { isAdmittedSubmissionConflict, isSessionNotFoundError } from './utils'

/** A retained identity may not be offered identityless: an earlier attempt of it may have been admitted. */
export class LegacySendUnconfirmed extends Error {}

/** A refusal the backend issued before admitting anything, so an identityless retry cannot duplicate a turn.
 *  4094 is the explicit capability refusal; 4000 is the legacy `hermes serve` contract refusing
 *  `submission_id` as an unknown key (version skew). */
export function isPreAdmissionRefusal(error: unknown): boolean {
  if (!error || typeof error !== 'object' || !('code' in error)) {
    return false
  }

  const { code, message } = error as { code?: unknown; message?: unknown }

  return code === 4094 || (code === 4000 && typeof message === 'string' && /submission_id/.test(message))
}

/** The server answered that it admitted nothing: session busy (4009), an ownership refusal (4090) other
 *  than an unconfirmed owner hand-off (the owner may already hold the send), a stale runtime id, or a
 *  pre-admission capability refusal. Timeouts, disconnects and malformed ACKs are not answers. */
export function isDefiniteSubmitRefusal(error: unknown): boolean {
  if (isSessionNotFoundError(error) || isPreAdmissionRefusal(error)) {
    return true
  }

  if (!(error instanceof JsonRpcGatewayError)) {
    return false
  }

  const reason = (error.data as { reason?: unknown } | undefined)?.reason

  return error.code === 4009 || (error.code === 4090 && reason !== 'SESSION_OWNER_UNCONFIRMED')
}

async function recordOutcome(
  key: string,
  entry: PreparedSubmission,
  outcome: NonNullable<PreparedSubmission['outcome']>
) {
  entry.outcome = entry.earlierUnknown ? 'unknown' : outcome
  // A failed save leaves the entry unknown, which only makes a later retry more careful.
  await writePreparedSubmission(key, entry).catch(error => console.warn('[prepared-submission-outcome]', error))
}

export const legacySubmissionPolicy = {
  /** An unknown identityless queue attempt, or a retained identity refused after an unknown earlier attempt. */
  unconfirmed(
    error: unknown,
    entry: PreparedSubmission,
    fromQueue: boolean | undefined,
    definite: (error: unknown) => boolean = isDefiniteSubmitRefusal
  ): boolean {
    return error instanceof LegacySendUnconfirmed || Boolean(fromQueue && entry.legacyAttempted && !definite(error))
  },

  async adopt(key: () => string, options: { submission_id?: string; fromQueue?: boolean } | undefined, queueKey: string | null, title: string) {
    const id = options?.submission_id
    const fromQueue = options?.fromQueue ?? false

    // Only an explicit retry reuses a retained identity. An ambiguous identityless send
    // cannot be deduplicated even after the server upgrades, so retire it before any RPC.
    try {
      const adopted = id ? await adoptPreparedSubmission(key(), id) : undefined

      if (isLegacyUnconfirmed(adopted?.entry)) {
        return await legacySubmissionPolicy.retire(adopted!.key, adopted!.entry, queueKey, title, fromQueue)
      }

      if (adopted?.entry.legacyAttempted) {
        // Heal pre-fix records where a definite refusal left `legacyAttempted: true` alongside `outcome: 'refused'`.
        adopted.entry.legacyAttempted = false
      }

      return adopted
    } catch (error) {
      notifyError(error, title)

      return false as const
    }
  },

  async sendIdentityless<T>(
    key: string,
    entry: PreparedSubmission,
    params: Record<string, unknown>,
    send: (params: Record<string, unknown>) => Promise<T>
  ): Promise<T> {
    entry.legacyAttempted = true
    await writePreparedSubmission(key, entry)
    const { submission_id: _id, ...legacyParams } = params

    try {
      return await send(legacyParams)
    } catch (error) {
      // Any definite refusal (4090 SESSION_NOT_OWNED, 4009 busy, 4094, stale runtime) proves
      // the backend admitted nothing, so a resend or recovery may safely retry it.
      if (isDefiniteSubmitRefusal(error)) {
        entry.legacyAttempted = false
        await writePreparedSubmission(key, entry).catch(writeError =>
          console.warn('[prepared-submission-legacy-clear]', writeError)
        )
      }

      throw error
    }
  },

  async fallback<T>(
    error: unknown,
    context: { admittedReceipt: T; preAdmission: boolean; legacyAttempted?: boolean; uncertain: boolean },
    sendIdentityless: () => Promise<T>
  ): Promise<T> {
    if (isAdmittedSubmissionConflict(error)) {
      return context.admittedReceipt
    }

    // Never downgrade on a timeout, malformed ACK or an ambiguous retry. A refusal now cannot erase an
    // earlier unknown admission: retire that intent instead of dropping its identity and admitting it twice.
    if (!context.preAdmission || context.legacyAttempted) {
      throw error
    }

    if (context.uncertain) {
      throw new LegacySendUnconfirmed()
    }

    return await sendIdentityless()
  },

  /** Snapshot BEFORE `begin` clears the last attempt's outcome. Only a proven refusal (or an abort before
   *  the submit left) makes a retained send "not sent"; no record at all is unknown. */
  uncertain: isPreparedEntryUncertain,

  /** Journal `entry` for the attempt about to start: until it ends its outcome is unknown, and an
   *  earlier attempt that ended unknown stays counted in `earlierUnknown`. */
  async begin(key: string, entry: PreparedSubmission, priorUnconfirmed = false): Promise<void> {
    // The adopted snapshot is authoritative even if this later read is unavailable.
    entry.earlierUnknown ||= priorUnconfirmed

    const earlier = await readPreparedSubmission(key).catch(() =>
      entry.earlierUnknown || entry.outcome === 'unknown' ? entry : undefined
    )

    if (earlier?.id === entry.id && (earlier.earlierUnknown || legacySubmissionPolicy.uncertain(earlier))) {
      entry.earlierUnknown = true
    }

    delete entry.outcome
    entry.updatedAt = Date.now()

    return writePreparedSubmission(key, entry)
  },

  /** The user switched chats after the entry was journaled and before the submit left: nothing was sent. */
  async aborted(key: string, entry: PreparedSubmission): Promise<void> {
    await recordOutcome(key, entry, 'aborted')
  },

  /** The submit failed: a definite refusal is `refused`, unless an earlier try of this submit went unanswered. */
  async failed(key: string, entry: PreparedSubmission, error: unknown, replayUncertain: boolean): Promise<unknown> {
    await recordOutcome(key, entry, isDefiniteSubmitRefusal(error) && !replayUncertain ? 'refused' : 'unknown')

    return error
  },

  /** Wraps the callback a recovery wrapper may call again. A call after an earlier one failed with anything
   *  but a definite refusal replays a send that may have been admitted: `onReplay` marks it uncertain. */
  noteUnansweredReplays<A extends unknown[], R>(run: (...args: A) => Promise<R>, onReplay: () => void) {
    let unanswered = false

    return async (...args: A): Promise<R> => {
      if (unanswered) {
        onReplay()
      }

      try {
        return await run(...args)
      } catch (error) {
        unanswered ||= !isDefiniteSubmitRefusal(error)
        throw error
      }
    }
  },

  async retire(
    key: string,
    entry: PreparedSubmission,
    queueKey: string | null,
    title: string,
    fromQueue = false
  ): Promise<false> {
    // Halt the exact queue entry before retiring: if the persisted queue cannot be updated (it throws), or a
    // queue send's entry cannot be found, preserve the prepared identity rather than let a later
    // auto-drain see it as a fresh send.
    const halted = haltQueuedPromptDrain(queueKey, entry.id)

    if (fromQueue && !halted) {
      throw new Error('Could not locate the halted prompt queue; its submission identity was preserved')
    }

    await removePreparedSubmission(key, entry.id).catch(error => console.warn('[prepared-submission-retire]', error))
    notify({ kind: 'warning', title, message: translateNow('promptNotices.legacySendUnconfirmed') })

    return false
  }
}
