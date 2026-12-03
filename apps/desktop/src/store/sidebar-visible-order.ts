import { canonicalOutcomeStatus } from '@/lib/session-outcome'
import { $messagingSessions, $sessions } from '@/store/session'
import { isSessionParked } from '@/store/session-blocked'

const ROW_SELECTOR = '[data-sidebar-session-id]'

// Only green / red stripes are stops; grey (parked) and the periodic loop
// glyph are skipped like a parked session.
const STEP_STRIPES = new Set(['attention', 'done', 'stuck'])

/** Visible sidebar session ids in DOM order (top to bottom, deduped). Falls
 *  back to `$sessions` when no sidebar row is mounted (sidebar hidden or
 *  headless test). */
export function sidebarSessionOrder(): string[] {
  const rows =
    typeof document !== 'undefined' ? [...document.querySelectorAll<HTMLElement>(ROW_SELECTOR)] : []

  const seen = new Set<string>()
  const ids: string[] = []

  for (const row of rows) {
    const id = row.dataset.sidebarSessionId

    if (id && !seen.has(id)) {
      seen.add(id)
      ids.push(id)
    }
  }

  if (ids.length > 0) {
    return ids
  }

  for (const session of $sessions.get()) {
    if (!seen.has(session.id)) {
      seen.add(session.id)
      ids.push(session.id)
    }
  }

  return ids
}

/** Whether a sidebar row shows a coloured status stripe — green (finished,
 *  waiting on you) or red (needs input / stalled). ⌘] / ⌘[ step only to
 *  these, so they land exactly where the sidebar shows a coloured bar. A
 *  session the user parked with ⌘B (grey stripe) is skipped. */
export function sessionHasStatusStripe(id: string): boolean {
  if (isSessionParked(id)) {
    return false
  }

  if (typeof document !== 'undefined') {
    const row = document.querySelector<HTMLElement>(`[data-sidebar-session-id="${CSS.escape(id)}"]`)

    if (row) {
      return STEP_STRIPES.has(row.dataset.sidebarStripe ?? '')
    }
  }

  const session =
    $sessions.get().find(s => s.id === id) ?? $messagingSessions.get().find(s => s.id === id)

  if (!session) {
    return false
  }

  if ((session.needs_you?.length ?? 0) > 0) {
    return true
  }

  return STEP_STRIPES.has(canonicalOutcomeStatus(session.outcome).stripe ?? '')
}

/**
 * The session `direction` steps from `currentId` in `order`, wrapping. With
 * `eligible`, skips sessions it rejects; null when nothing else qualifies.
 * An unknown current id steps from just outside the list (first / last).
 */
export function stepSessionId(
  order: readonly string[],
  currentId: null | string,
  direction: 1 | -1,
  eligible?: (id: string) => boolean
): null | string {
  const n = order.length

  if (n === 0) {
    return null
  }

  const at = currentId ? order.indexOf(currentId) : -1
  const start = at >= 0 ? at : direction === 1 ? -1 : n

  for (let step = 1; step <= n; step += 1) {
    const id = order[(((start + direction * step) % n) + n) % n]

    if (id !== currentId && (!eligible || eligible(id))) {
      return id
    }
  }

  return null
}

/** ⌘] / ⌘[: next session with a status stripe (green / red); null when none
 *  has one. ⇧ (`anySession`) steps to the plain neighbour. `fallbackToAny`
 *  (archive → next) takes the plain neighbour when no row has a stripe.
 *  Sessions blocked with ⌘B are skipped by every variant. */
export function nextSidebarSessionId(
  currentId: null | string,
  direction: 1 | -1,
  anySession: boolean,
  fallbackToAny = false
): null | string {
  const order = sidebarSessionOrder()
  const notBlocked = (id: string) => !isSessionParked(id)

  if (anySession) {
    return stepSessionId(order, currentId, direction, notBlocked)
  }

  const striped = stepSessionId(order, currentId, direction, sessionHasStatusStripe)

  return striped ?? (fallbackToAny ? stepSessionId(order, currentId, direction, notBlocked) : null)
}
