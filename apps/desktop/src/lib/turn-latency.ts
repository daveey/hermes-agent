/** One identifier-only send → first visible prose span per traced turn. */
import { emitGatewayEvent } from '@/contrib/events'

export interface TurnTraceIds {
  trace_id: string
  root_span_id: string
}
interface PendingTurn {
  ids: TurnTraceIds
  runtimeId: string
  session_id: string
  gateway?: string
  profile?: string
  start: number
  mono: number
  turnId?: string
  finishing: boolean
}
const pending = new Map<string, PendingTurn>()
const valid = (ids: TurnTraceIds) =>
  /^[a-f0-9]{32}$/.test(ids?.trace_id) &&
  !/^0+$/.test(ids.trace_id) &&
  /^[a-f0-9]{16}$/.test(ids?.root_span_id) &&
  !/^0+$/.test(ids.root_span_id)
const random = (n: number) =>
  Array.from(crypto.getRandomValues(new Uint8Array(n)), v => v.toString(16).padStart(2, '0')).join('')

const prune = () => {
  for (const [id, value] of pending) {
    if (performance.now() - value.mono > 3_600_000) {
      pending.delete(id)
    }
  }

  while (pending.size >= 64) {
    pending.delete(pending.keys().next().value!)
  }
}

/** Kept in prepared submission params, so transport retries retain the exact IDs. */
export const captureTurnLatencyStart = () => ({ start: Date.now(), mono: performance.now() })

export function beginTurnLatency(
  runtimeId: string,
  session_id: string,
  gateway?: string,
  profile?: string,
  began = captureTurnLatencyStart()
): TurnTraceIds | undefined {
  try {
    if (document.visibilityState === 'hidden') {
      return undefined
    }
    prune()
    const ids = { trace_id: random(16), root_span_id: random(8) }
    pending.set(ids.trace_id, { ids, runtimeId, session_id, gateway, profile, ...began, finishing: false })

    return ids
  } catch {
    return undefined
  }
}

/** A frame is only a candidate: actual matching prose must commit and paint. */
export function noteTurnLatencyDelta(
  runtimeId: string,
  ids: TurnTraceIds | undefined,
  turnId: string | undefined,
  text: string
): void {
  if (!ids || !valid(ids) || !turnId || !text.trim()) {
    return
  }
  const span = pending.get(ids.trace_id)

  if (span && span.runtimeId === runtimeId && span.ids.root_span_id === ids.root_span_id && !span.turnId) {
    span.turnId = turnId
  }
}

/** Bind recovery's new runtime without changing trace identity or the original send clock. */
export function rebindTurnLatency(ids: unknown, runtimeId: string): void {
  if (!ids || typeof ids !== 'object') {
    return
  }
  const wire = ids as TurnTraceIds

  if (!valid(wire)) {
    return
  }
  const span = pending.get(wire.trace_id)

  if (span && span.ids.root_span_id === wire.root_span_id && !span.turnId) {
    span.runtimeId = runtimeId
  }
}

export function prepareTurnLatency(
  retained: unknown,
  options: { displayKind?: string; voiceTurn?: boolean; fromQueue?: boolean } | undefined,
  queued: boolean,
  runtimeId: string,
  storedId: string | null | undefined,
  began: ReturnType<typeof captureTurnLatencyStart>
): { latency_trace?: TurnTraceIds } {
  if (retained || options?.displayKind === 'hidden' || options?.voiceTurn || options?.fromQueue || queued) {
    return {}
  }
  const ids = beginTurnLatency(runtimeId, storedId ?? runtimeId, undefined, undefined, began)

  return ids ? { latency_trace: ids } : {}
}

export function turnLatencyParams(params: Record<string, unknown>, runtimeId: string): Record<string, unknown> {
  rebindTurnLatency(params.latency_trace, runtimeId)

  return { ...params, session_id: runtimeId }
}

function clipsText(element: HTMLElement, rect: DOMRect): boolean {
  const style = getComputedStyle(element)

  if (
    style.visibility === 'hidden' ||
    style.visibility === 'collapse' ||
    style.display === 'none' ||
    style.opacity === '0'
  ) {
    return true
  }

  if (!/(auto|scroll|hidden|clip)/.test(style.overflow + style.overflowY)) {
    return false
  }
  const clip = element.getBoundingClientRect()

  return (
    clip.width > 0 &&
    clip.height > 0 &&
    (rect.bottom <= clip.top || rect.top >= clip.bottom || rect.right <= clip.left || rect.left >= clip.right)
  )
}

/** Called from the matching text part's effect, not from a network or store callback. */
export function finishTurnLatencyPaint(
  runtimeId: string | null,
  turnId: string | undefined,
  element: HTMLElement | null,
  stillValid: () => boolean
): () => void {
  const span = [...pending.values()].find(s => s.runtimeId === runtimeId && s.turnId === turnId && turnId)

  if (!span || span.finishing || !element || typeof requestAnimationFrame !== 'function') {
    return () => {}
  }

  const shown = () => {
    if (
      document.visibilityState === 'hidden' ||
      !element.isConnected ||
      !element.textContent?.trim() ||
      !stillValid()
    ) {
      return false
    }
    const rect = element.getClientRects()[0]

    if (!rect || rect.bottom <= 0 || rect.right <= 0 || rect.top >= innerHeight || rect.left >= innerWidth) {
      return false
    }

    for (let ancestor: HTMLElement | null = element; ancestor; ancestor = ancestor.parentElement) {
      if (clipsText(ancestor, rect)) {
        return false
      }
    }

    return true
  }

  if (!shown()) {
    return () => {}
  }
  let mounted = true
  span.finishing = true
  requestAnimationFrame(() =>
    requestAnimationFrame(() => {
      if (!mounted || pending.get(span.ids.trace_id) !== span) {
        return
      }
      span.finishing = false

      if (!shown()) {
        pending.delete(span.ids.trace_id)

        return
      }

      pending.delete(span.ids.trace_id)
      emitGatewayEvent({
        type: 'desktop.turn_latency',
        payload: {
          name: 'turn.send',
          ...span.ids,
          session_id: span.session_id,
          gateway: span.gateway,
          profile: span.profile,
          start_ms: span.start,
          duration_ms: performance.now() - span.mono
        }
      })
    })
  )

  return () => {
    mounted = false
    span.finishing = false
  }
}

export function resetTurnLatency(): void {
  pending.clear()
}

if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') {
      resetTurnLatency()
    }
  })
}
