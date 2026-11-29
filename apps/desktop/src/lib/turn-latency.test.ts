import { afterEach, beforeEach, expect, test, vi } from 'vitest'

import { onGatewayEvent } from '@/contrib/events'

import {
  beginTurnLatency,
  captureTurnLatencyStart,
  finishTurnLatencyPaint,
  noteTurnLatencyDelta,
  rebindTurnLatency,
  resetTurnLatency
} from './turn-latency'

let frames: Array<() => void> = []
let events: Array<Record<string, unknown>> = []

let off = () => {}
let mono = 100
let element: HTMLDivElement

const frame = () => {
  const run = frames
  frames = []
  run.forEach(fn => fn())
}
beforeEach(() => {
  events = []
  frames = []
  mono = 100
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' })
  vi.spyOn(performance, 'now').mockImplementation(() => mono)
  vi.stubGlobal('requestAnimationFrame', (fn: () => void) => frames.push(fn))
  element = document.createElement('div')
  element.textContent = 'reply'
  document.body.append(element)
  vi.spyOn(element, 'getClientRects').mockReturnValue([new DOMRect(10, 10, 100, 20)] as unknown as DOMRectList)
  off = onGatewayEvent('desktop.turn_latency', event => events.push({ ...event.payload }))
})
afterEach(() => {
  off()
  element.remove()
  resetTurnLatency()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

test('includes preparation and recovery, waits for two frames, retains original identifiers', () => {
  const began = captureTurnLatencyStart()
  mono += 500
  const ids = beginTurnLatency('old-runtime', 'stored', undefined, undefined, began)!
  rebindTurnLatency(ids, 'new-runtime')
  noteTurnLatencyDelta('new-runtime', ids, 'turn', 'reply')
  finishTurnLatencyPaint('new-runtime', 'turn', element, () => true)
  expect(events).toEqual([])
  frame()
  expect(events).toEqual([])
  mono += 30
  frame()
  expect(events).toEqual([
    {
      ...ids,
      name: 'turn.send',
      session_id: 'stored',
      gateway: undefined,
      profile: undefined,
      start_ms: began.start,
      duration_ms: 530
    }
  ])
  finishTurnLatencyPaint('new-runtime', 'turn', element, () => true)
  frame()
  frame()
  expect(events).toHaveLength(1)
})

test('wrong runtime, parent, turn, and empty text do not complete a different trace', () => {
  const ids = beginTurnLatency('runtime', 'stored')!
  noteTurnLatencyDelta('wrong', ids, 'turn', 'reply')
  noteTurnLatencyDelta('runtime', { ...ids, root_span_id: 'a'.repeat(16) }, 'turn', 'reply')
  noteTurnLatencyDelta('runtime', ids, 'turn', '   ')
  finishTurnLatencyPaint('runtime', 'turn', element, () => true)
  frame()
  frame()
  expect(events).toEqual([])
  noteTurnLatencyDelta('runtime', ids, 'turn', 'reply')
  finishTurnLatencyPaint('runtime', 'another-turn', element, () => true)
  frame()
  frame()
  expect(events).toEqual([])
})

test.each(['offscreen', 'hidden', 'unmounted', 'pane-hidden'])('does not count %s text as visible paint', kind => {
  const ids = beginTurnLatency('runtime', 'stored')!
  noteTurnLatencyDelta('runtime', ids, 'turn', 'reply')

  if (kind === 'offscreen') {
    vi.mocked(element.getClientRects).mockReturnValue([
      new DOMRect(0, innerHeight + 10, 100, 20)
    ] as unknown as DOMRectList)
  }

  if (kind === 'hidden') {
    element.style.visibility = 'hidden'
  }

  if (kind === 'unmounted') {
    element.remove()
  }
  finishTurnLatencyPaint('runtime', 'turn', element, () => kind !== 'pane-hidden')
  frame()
  frame()
  expect(events).toEqual([])
})

test('unmount or hidden document between commit and paint cannot emit', () => {
  const ids = beginTurnLatency('runtime', 'stored')!
  noteTurnLatencyDelta('runtime', ids, 'turn', 'reply')
  const cancel = finishTurnLatencyPaint('runtime', 'turn', element, () => true)
  frame()
  cancel()
  frame()
  expect(events).toEqual([])
  finishTurnLatencyPaint('runtime', 'turn', element, () => true)
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' })
  document.dispatchEvent(new Event('visibilitychange'))
  frame()
  frame()
  expect(events).toEqual([])
})
