import {
  type CanonicalOutcomeStatus,
  canonicalOutcomeStatus,
  isCanonicalLiveOwnTurn,
  isCanonicalMutedOutcome
} from '@/lib/session-outcome'
import { isFreshMuteWrite, type MuteWrite } from '@/store/session-blocked'
import type { SessionStatusStripe } from '@/store/session-dot-state'
import type { SessionOutcome } from '@/types/session-outcome'

export interface OptimisticParkStatus {
  /** `'park'` or `'needs_you'` when a local state overrode canonical paint; otherwise `null`. */
  localOverride: 'needs_you' | 'park' | null
  /** Whether the painted stripe came from the canonical backend envelope (false while locally overridden). */
  outcomePainted: boolean
  /** True when the user pressed ⌘B to park during a live own turn (running beats park, pending visual shown). */
  parkPending: boolean
  /** The resolved stripe to paint (`null` = no stripe / hollow dot). */
  stripe: null | SessionStatusStripe
}

/**
 * [daveey] Overlay a fresh ⌘B write (`muteWriteFor(id)` within its guard window) and any open
 * NEEDS YOU / clarify ask over canonical status:
 *
 * Precedence:
 * - Fresh ⌘B park write over non-running row: `'blocked'` (grey) with `localOverride = 'park'`.
 * - Explicit muted/parked row (without an unpark write): stays `'blocked'` (grey).
 * - Open NEEDS YOU / clarify ask on any non-muted row: ALWAYS `'stuck'` (red), NEVER `'done'` (green).
 * - Live own turn + park write: running beats park (stripe stays canonical running), `parkPending = true`.
 * - Unpark write over muted canonical: pre-mute stripe (if non-blocked) or `null` (`none`), or `'stuck'` if NEEDS YOU is open.
 * - Otherwise: canonical status verbatim, no `local_override`.
 */
export function resolveOptimisticParkStatus(
  outcome: null | SessionOutcome | undefined,
  write: MuteWrite | undefined,
  canonical: CanonicalOutcomeStatus = canonicalOutcomeStatus(outcome),
  now: number = Date.now(),
  hasOpenNeedsYou = false
): OptimisticParkStatus {
  const basePainted = canonical.status === 'canonical'

  let resolved: OptimisticParkStatus

  if (!isFreshMuteWrite(write, now)) {
    resolved = {
      localOverride: null,
      outcomePainted: basePainted,
      parkPending: false,
      stripe: canonical.stripe
    }
  } else {
    const canonicalMuted = isCanonicalMutedOutcome(outcome)

    if (write.value) {
      if (isCanonicalLiveOwnTurn(outcome)) {
        resolved = {
          localOverride: null,
          outcomePainted: basePainted,
          parkPending: true,
          stripe: canonical.stripe
        }
      } else if (canonicalMuted) {
        resolved = {
          localOverride: null,
          outcomePainted: basePainted,
          parkPending: false,
          stripe: canonical.stripe
        }
      } else {
        resolved = {
          localOverride: 'park',
          outcomePainted: false,
          parkPending: false,
          stripe: 'blocked'
        }
      }
    } else if (!canonicalMuted) {
      resolved = {
        localOverride: null,
        outcomePainted: basePainted,
        parkPending: false,
        stripe: canonical.stripe
      }
    } else {
      const fallback = write.priorStripe && write.priorStripe !== 'blocked' ? write.priorStripe : null

      resolved = {
        localOverride: 'park',
        outcomePainted: false,
        parkPending: false,
        stripe: fallback
      }
    }
  }

  // Open NEEDS YOU / clarify ask NEVER paints green (`done`) or non-red on an unmuted session.
  if (hasOpenNeedsYou && resolved.stripe !== 'blocked') {
    if (resolved.stripe === 'stuck') {
      return resolved
    }

    return {
      localOverride: 'needs_you',
      outcomePainted: false,
      parkPending: false,
      stripe: 'stuck'
    }
  }

  return resolved
}
