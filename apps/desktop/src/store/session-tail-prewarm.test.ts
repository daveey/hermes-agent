import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { SessionInfo, SessionMessagesResponse } from '@/types/hermes'

import { $gatewayState, $selectedStoredSessionId } from './session'
import { $sessionStates } from './session-states'
import {
  beginForegroundSessionResume,
  cancelHoverPrewarm,
  cancelIdlePrewarm,
  HOVER_PREWARM_DEBOUNCE_MS,
  IDLE_PREWARM_INITIAL_DELAY_MS,
  IDLE_PREWARM_ITEM_DELAY_MS,
  IDLE_PREWARM_MAX_SESSIONS,
  isForegroundSessionResumeInFlight,
  prewarmSessionTail,
  resetSessionTailPrewarmForTests,
  scheduleHoverPrewarm,
  scheduleIdlePrewarm,
  withForegroundSessionResume
} from './session-tail-prewarm'
import {
  clearTranscriptTails,
  isTranscriptTailFresh,
  loadTranscriptTail,
  saveTranscriptTail,
  transcriptTailVersion
} from './transcript-tail-cache'

function makeSession(overrides: Partial<SessionInfo> & { id: string }): SessionInfo {
  return {
    ended_at: null,
    input_tokens: 0,
    is_active: false,
    last_active: 1_700_000_100,
    message_count: 6,
    model: 'claude-sonnet',
    output_tokens: 0,
    profile: 'default',
    started_at: 1_700_000_000,
    ...overrides
  } as SessionInfo
}

function makeMessagesResponse(sessionId: string, text = 'hello'): SessionMessagesResponse {
  return {
    messages: [
      { content: 'hi', role: 'user', timestamp: 1_700_000_001 },
      { content: text, role: 'assistant', timestamp: 1_700_000_002 }
    ],
    session_id: sessionId
  } as SessionMessagesResponse
}

beforeEach(() => {
  vi.useFakeTimers()
  window.localStorage.clear()
  clearTranscriptTails()
  resetSessionTailPrewarmForTests()
  $gatewayState.set('open')
  $selectedStoredSessionId.set(null)
  $sessionStates.set({})
})

afterEach(() => {
  resetSessionTailPrewarmForTests()
  clearTranscriptTails()
  window.localStorage.clear()
  vi.useRealTimers()
})

describe('session tail pre-warm', () => {
  it('debounces hover prefetch by 150ms and cancels cleanly on mouse leave', async () => {
    const fetchLatestMessages = vi.fn(async (id: string) => makeMessagesResponse(id))
    const session = makeSession({ id: 'sess-hover-1' })

    const cancel = scheduleHoverPrewarm(session, 'default', { fetchLatestMessages })

    await vi.advanceTimersByTimeAsync(HOVER_PREWARM_DEBOUNCE_MS - 10)
    expect(fetchLatestMessages).not.toHaveBeenCalled()

    cancel()
    await vi.advanceTimersByTimeAsync(500)
    expect(fetchLatestMessages).not.toHaveBeenCalled()

    scheduleHoverPrewarm(session, 'default', { fetchLatestMessages })
    await vi.advanceTimersByTimeAsync(HOVER_PREWARM_DEBOUNCE_MS)

    expect(fetchLatestMessages).toHaveBeenCalledTimes(1)
    expect(fetchLatestMessages).toHaveBeenCalledWith('sess-hover-1', 'default', { passive: true })
    expect(loadTranscriptTail('sess-hover-1', 'default')).toHaveLength(2)
    expect(isTranscriptTailFresh('sess-hover-1', 'default', transcriptTailVersion(session))).toBe(true)
  })

  it('cancels pending hover timer by session id', async () => {
    const fetchLatestMessages = vi.fn(async (id: string) => makeMessagesResponse(id))
    const session = makeSession({ id: 'sess-hover-2' })

    scheduleHoverPrewarm(session, 'default', { fetchLatestMessages })
    cancelHoverPrewarm('other-id')
    await vi.advanceTimersByTimeAsync(HOVER_PREWARM_DEBOUNCE_MS)
    expect(fetchLatestMessages).toHaveBeenCalledTimes(1)

    const session2 = makeSession({ id: 'sess-hover-3' })
    scheduleHoverPrewarm(session2, 'default', { fetchLatestMessages })
    cancelHoverPrewarm('sess-hover-3')
    await vi.advanceTimersByTimeAsync(HOVER_PREWARM_DEBOUNCE_MS)
    expect(fetchLatestMessages).toHaveBeenCalledTimes(1)
  })

  it('issues zero network requests when cached tail version already matches', async () => {
    const fetchLatestMessages = vi.fn(async (id: string) => makeMessagesResponse(id))
    const session = makeSession({ id: 'sess-fresh', last_active: 1_700_000_500, message_count: 10 })

    saveTranscriptTail(
      session.id,
      [{ id: 'm1', parts: [{ text: 'cached', type: 'text' }], role: 'assistant' } as never],
      'default',
      { version: transcriptTailVersion(session) }
    )

    scheduleHoverPrewarm(session, 'default', { fetchLatestMessages })
    await vi.advanceTimersByTimeAsync(500)
    expect(fetchLatestMessages).not.toHaveBeenCalled()

    // When message_count advances, cache is stale and pre-warm fetches once.
    const updated = makeSession({ id: 'sess-fresh', last_active: 1_700_000_510, message_count: 11 })
    scheduleHoverPrewarm(updated, 'default', { fetchLatestMessages })
    await vi.advanceTimersByTimeAsync(HOVER_PREWARM_DEBOUNCE_MS)
    expect(fetchLatestMessages).toHaveBeenCalledTimes(1)
    expect(isTranscriptTailFresh(updated.id, 'default', transcriptTailVersion(updated))).toBe(true)
  })

  it('walks at most top 8 sessions strictly serially with 250ms pacing and skips ineligible rows', async () => {
    let activeFetches = 0
    let maxConcurrent = 0
    const fetchedOrder: string[] = []

    const fetchLatestMessages = vi.fn(async (id: string) => {
      activeFetches += 1
      maxConcurrent = Math.max(maxConcurrent, activeFetches)
      fetchedOrder.push(id)

      await new Promise(resolve => setTimeout(resolve, 20))
      activeFetches -= 1

      return makeMessagesResponse(id)
    })

    // 10 sessions: top 8 considered, last 2 ignored.
    const sessions = Array.from({ length: 10 }, (_, idx) =>
      makeSession({ id: `s-${idx}`, last_active: 1_700_000_100 + idx, message_count: idx === 2 ? 0 : 4 })
    )

    // s-0 is active
    $selectedStoredSessionId.set('s-0')

    // s-1 is warm in memory
    $sessionStates.set({
      'rt-1': {
        messages: [{ id: 'warm', parts: [{ text: 'ok', type: 'text' }], role: 'assistant' }],
        storedSessionId: 's-1'
      } as never
    })

    // s-2 has message_count === 0 (set above)
    // s-3 is already fresh in localStorage
    saveTranscriptTail(
      's-3',
      [{ id: 'cached', parts: [{ text: 'ok', type: 'text' }], role: 'assistant' } as never],
      'default',
      { version: transcriptTailVersion(sessions[3]) }
    )

    scheduleIdlePrewarm(sessions, 'default', { fetchLatestMessages })

    // Initial settle delay before first fetch
    await vi.advanceTimersByTimeAsync(IDLE_PREWARM_INITIAL_DELAY_MS - 10)
    expect(fetchedOrder).toEqual([])

    // First eligible item (s-4) starts right after initial delay (s-0..s-3 skipped with 0 delay)
    await vi.advanceTimersByTimeAsync(15)
    expect(fetchedOrder).toEqual(['s-4'])

    // Still in flight (20ms) + 250ms inter-item delay: s-5 must not start early
    await vi.advanceTimersByTimeAsync(20 + IDLE_PREWARM_ITEM_DELAY_MS - 20)
    expect(fetchedOrder).toEqual(['s-4'])

    // Advance enough for all remaining eligible top-8 items (s-5, s-6, s-7)
    await vi.advanceTimersByTimeAsync(5_000)

    expect(IDLE_PREWARM_MAX_SESSIONS).toBe(8)
    expect(fetchedOrder).toEqual(['s-4', 's-5', 's-6', 's-7'])
    expect(maxConcurrent).toBe(1)
  })

  it('pauses and skips pre-warming when disconnected or when a foreground resume is in flight', async () => {
    const fetchLatestMessages = vi.fn(async (id: string) => makeMessagesResponse(id))
    const s1 = makeSession({ id: 'sess-conn-1' })
    const s2 = makeSession({ id: 'sess-conn-2' })

    // Disconnected gateway -> 0 requests
    $gatewayState.set('closed')
    scheduleHoverPrewarm(s1, 'default', { fetchLatestMessages })
    scheduleIdlePrewarm([s1, s2], 'default', { fetchLatestMessages })
    await vi.advanceTimersByTimeAsync(2_000)
    expect(fetchLatestMessages).not.toHaveBeenCalled()

    // Connected, but foreground resume starts before timers fire -> cancels & blocks
    $gatewayState.set('open')
    scheduleHoverPrewarm(s1, 'default', { fetchLatestMessages })
    scheduleIdlePrewarm([s1, s2], 'default', { fetchLatestMessages })

    const release = beginForegroundSessionResume()
    expect(isForegroundSessionResumeInFlight()).toBe(true)

    await vi.advanceTimersByTimeAsync(2_000)
    expect(fetchLatestMessages).not.toHaveBeenCalled()

    // While still in flight, new schedules are also skipped
    scheduleHoverPrewarm(s2, 'default', { fetchLatestMessages })
    await vi.advanceTimersByTimeAsync(500)
    expect(fetchLatestMessages).not.toHaveBeenCalled()

    // Releasing restores normal pre-warming (idempotent release)
    release()
    release()
    expect(isForegroundSessionResumeInFlight()).toBe(false)

    scheduleHoverPrewarm(s2, 'default', { fetchLatestMessages })
    await vi.advanceTimersByTimeAsync(HOVER_PREWARM_DEBOUNCE_MS)
    expect(fetchLatestMessages).toHaveBeenCalledTimes(1)
    expect(fetchLatestMessages).toHaveBeenCalledWith('sess-conn-2', 'default', { passive: true })
  })

  it('deduplicates concurrent in-flight pre-warms for the same session and scope', async () => {
    let resolveFetch!: (res: SessionMessagesResponse) => void

    const fetchLatestMessages = vi.fn(
      () =>
        new Promise<SessionMessagesResponse>(resolve => {
          resolveFetch = resolve
        })
    )

    const session = makeSession({ id: 'sess-dedup' })
    const p1 = prewarmSessionTail(session, 'default', { fetchLatestMessages })
    const p2 = prewarmSessionTail(session, 'default', { fetchLatestMessages })

    expect(await p2).toBe(false)
    expect(fetchLatestMessages).toHaveBeenCalledTimes(1)

    resolveFetch(makeMessagesResponse('sess-dedup'))
    expect(await p1).toBe(true)
  })

  it('swallows fetch errors silently and continues serial idle pre-warm', async () => {
    const fetchLatestMessages = vi.fn(async (id: string) => {
      if (id === 'sess-err-1') {
        throw new Error('503 hub busy')
      }

      return makeMessagesResponse(id)
    })

    const sessions = [makeSession({ id: 'sess-err-1' }), makeSession({ id: 'sess-err-2' })]

    scheduleIdlePrewarm(sessions, 'default', { fetchLatestMessages })
    await vi.advanceTimersByTimeAsync(2_000)

    expect(fetchLatestMessages).toHaveBeenCalledTimes(2)
    expect(loadTranscriptTail('sess-err-1', 'default')).toBeNull()
    expect(loadTranscriptTail('sess-err-2', 'default')).toHaveLength(2)

    cancelIdlePrewarm()
  })

  it('drops late prewarm responses when clearTranscriptTails runs mid-flight', async () => {
    let resolveFetch!: (res: SessionMessagesResponse) => void

    const fetchLatestMessages = vi.fn(
      () =>
        new Promise<SessionMessagesResponse>(resolve => {
          resolveFetch = resolve
        })
    )

    const session = makeSession({ id: 'sess-rehome' })
    const inflight = prewarmSessionTail(session, 'default', { fetchLatestMessages })

    // Let the deferred microtask invoke fetchLatestMessages before clearing.
    await Promise.resolve()
    expect(fetchLatestMessages).toHaveBeenCalledTimes(1)

    // Gateway switch wipes the cache while the speculative read is in flight.
    clearTranscriptTails()

    resolveFetch(makeMessagesResponse('sess-rehome'))
    await inflight

    expect(loadTranscriptTail('sess-rehome', 'default')).toBeNull()
  })

  it('cleans up in-flight deduplication when fetchLatestMessages throws synchronously', async () => {
    let attempt = 0

    const fetchLatestMessages = vi.fn((id: string) => {
      attempt += 1

      if (attempt === 1) {
        throw new Error('sync transport error')
      }

      return Promise.resolve(makeMessagesResponse(id))
    })

    const session = makeSession({ id: 'sess-sync-throw' })

    await prewarmSessionTail(session, 'default', { fetchLatestMessages })
    expect(loadTranscriptTail('sess-sync-throw', 'default')).toBeNull()

    // Subsequent prewarm for the same (scope, id) must NOT be stuck behind a leaked key.
    await prewarmSessionTail(session, 'default', { fetchLatestMessages })
    expect(fetchLatestMessages).toHaveBeenCalledTimes(2)
    expect(loadTranscriptTail('sess-sync-throw', 'default')).toHaveLength(2)
  })

  it('withForegroundSessionResume pauses prewarm during execution and releases on rejection', async () => {
    const wrappedOk = withForegroundSessionResume(async (value: string) => {
      expect(isForegroundSessionResumeInFlight()).toBe(true)

      return `ok:${value}`
    })

    expect(await wrappedOk('a')).toBe('ok:a')
    expect(isForegroundSessionResumeInFlight()).toBe(false)

    const wrappedFail = withForegroundSessionResume(async () => {
      expect(isForegroundSessionResumeInFlight()).toBe(true)
      throw new Error('boom')
    })

    await expect(wrappedFail()).rejects.toThrow('boom')
    expect(isForegroundSessionResumeInFlight()).toBe(false)
  })
})
