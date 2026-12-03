import { afterEach, describe, expect, it, vi } from 'vitest'

import { rehydrateLiveSessionStatuses, resetLiveRuntimeTracking } from '@/app/contrib/hooks/use-background-sync'
import { handleToolProgressEvent } from '@/app/session/hooks/use-message-stream/gateway-event/tools'
import type { GatewayEventContext } from '@/app/session/hooks/use-message-stream/gateway-event/types'
import { createClientSessionState } from '@/lib/chat-runtime'
import { $activeSessionId } from '@/store/session'
import { $sessionStates, publishSessionState } from '@/store/session-states'
import { $toolProgressFor, clearSessionToolProgress, setToolProgress } from '@/store/tool-progress'

const RUNTIME = 'rt-long-tool-1'
const STORED = 'local-long-tool-1'

afterEach(() => {
  $activeSessionId.set(null)
  $sessionStates.set({})
  clearSessionToolProgress(RUNTIME)
  resetLiveRuntimeTracking()
})

describe('long-running tool liveness in Desktop UI', () => {
  it('propagates last_activity_description from session.active_list while working and clears when idle', () => {
    rehydrateLiveSessionStatuses({
      sessions: [
        {
          active_turn_state: 'waiting_tool',
          id: RUNTIME,
          last_active: Math.floor(Date.now() / 1000),
          last_activity_description: 'terminal command running (110s elapsed)',
          session_key: STORED,
          status: 'working'
        }
      ]
    })

    expect($sessionStates.get()[RUNTIME]?.busy).toBe(true)
    expect($sessionStates.get()[RUNTIME]?.lastActivityDescription).toBe('terminal command running (110s elapsed)')

    rehydrateLiveSessionStatuses({
      sessions: [
        {
          active_turn_state: 'idle',
          id: RUNTIME,
          last_active: Math.floor(Date.now() / 1000),
          last_activity_description: null,
          session_key: STORED,
          status: 'idle'
        }
      ]
    })

    expect($sessionStates.get()[RUNTIME]?.busy).toBe(false)
    expect($sessionStates.get()[RUNTIME]?.lastActivityDescription).toBeNull()
  })

  it('treats authoritative active_turn_state waiting_tool as working even if status lags as idle', () => {
    rehydrateLiveSessionStatuses({
      sessions: [
        {
          active_turn_state: 'waiting_tool',
          id: RUNTIME,
          last_active: Math.floor(Date.now() / 1000),
          last_activity_description: 'terminal command running (90s elapsed)',
          session_key: STORED,
          status: 'idle'
        }
      ]
    })

    expect($sessionStates.get()[RUNTIME]?.busy).toBe(true)
    expect($sessionStates.get()[RUNTIME]?.lastActivityDescription).toBe('terminal command running (90s elapsed)')
  })

  it('clears stale tool progress when a session transitions to idle or vanishes on poll', () => {
    rehydrateLiveSessionStatuses({
      sessions: [
        {
          active_turn_state: 'waiting_tool',
          id: RUNTIME,
          last_active: Math.floor(Date.now() / 1000),
          last_activity_description: 'terminal command running (20s elapsed)',
          session_key: STORED,
          status: 'working'
        }
      ]
    })
    setToolProgress(RUNTIME, 'call-1', { message: 'terminal command running (20s elapsed)', percent: null })
    expect($toolProgressFor(RUNTIME, 'call-1').get()?.message).toBe('terminal command running (20s elapsed)')

    rehydrateLiveSessionStatuses({ sessions: [] })
    expect($toolProgressFor(RUNTIME, 'call-1').get()).toBeUndefined()
  })

  it('settles turnLive, streamId, turnStartedAt, tool progress, and open tool parts on explicit idle poll', () => {
    $activeSessionId.set(RUNTIME)
    publishSessionState(RUNTIME, {
      ...createClientSessionState(STORED),
      awaitingResponse: true,
      busy: true,
      lastActivityDescription: 'terminal command running (45s elapsed)',
      messages: [
        {
          id: 'asst-idle-1',
          parts: [
            {
              args: { command: 'pytest' },
              argsText: '{"command":"pytest"}',
              timestamp: 1700000000,
              toolCallId: 'call-open-1',
              toolName: 'terminal',
              type: 'tool-call'
            }
          ],
          pending: false,
          role: 'assistant',
          timestamp: 1700000000
        }
      ],
      sawAssistantPayload: true,
      streamId: 'asst-idle-1',
      turnLive: true,
      turnStartedAt: 1700000000
    })
    setToolProgress(RUNTIME, 'call-open-1', { message: 'terminal command running (45s elapsed)', percent: null })

    rehydrateLiveSessionStatuses({
      sessions: [
        {
          active_turn_state: 'idle',
          id: RUNTIME,
          last_active: Math.floor(Date.now() / 1000),
          last_activity_description: null,
          session_key: STORED,
          status: 'idle'
        }
      ]
    })

    const settled = $sessionStates.get()[RUNTIME]

    expect(settled?.busy).toBe(false)
    expect(settled?.awaitingResponse).toBe(false)
    expect(settled?.turnLive).toBe(false)
    expect(settled?.streamId).toBeNull()
    expect(settled?.turnStartedAt).toBeNull()
    expect(settled?.lastActivityDescription).toBeNull()
    expect($toolProgressFor(RUNTIME, 'call-open-1').get()).toBeUndefined()

    const part = settled?.messages[0]?.parts[0]

    expect(part?.type).toBe('tool-call')

    if (part?.type === 'tool-call') {
      expect(part.completedAt).toBe(1700000000)
    }
  })

  it('unseals batched tool call ids (<call_id>:<index>) when tool.progress arrives for the base id', () => {
    publishSessionState(RUNTIME, {
      ...createClientSessionState(STORED),
      busy: false,
      messages: [
        {
          id: 'asst-batch-1',
          parts: [
            {
              args: { command: 'pytest' },
              argsText: '{"command":"pytest"}',
              completedAt: 1700000000,
              toolCallId: 'call-batch:0',
              toolName: 'terminal',
              type: 'tool-call'
            }
          ],
          pending: false,
          role: 'assistant',
          timestamp: 1700000000
        }
      ]
    })

    const updateSessionState = vi.fn((sid: string, updater: (state: any) => any) => {
      const prev = $sessionStates.get()[sid]

      if (!prev) {
        return
      }

      const next = updater(prev)

      if (next !== prev) {
        publishSessionState(sid, next)
      }
    })

    const ctx = {
      deps: {
        sessionInterrupted: () => false,
        updateSessionState
      },
      event: { type: 'tool.progress' },
      payload: {
        message: 'batch step running',
        name: 'terminal',
        percent: null,
        progress: 10,
        tool_id: 'call-batch',
        total: null
      },
      sessionId: RUNTIME
    } as unknown as GatewayEventContext

    expect(handleToolProgressEvent(ctx)).toBe(true)

    const part = $sessionStates.get()[RUNTIME]?.messages[0]?.parts[0]

    expect(part?.type).toBe('tool-call')

    if (part?.type === 'tool-call') {
      expect(part.completedAt).toBeUndefined()
    }
  })

  it('unseals a sealed-without-result tool call and updates lastActivityDescription when tool.progress arrives', () => {
    publishSessionState(RUNTIME, {
      ...createClientSessionState(STORED),
      busy: false,
      messages: [
        {
          id: 'asst-1',
          parts: [
            {
              args: { command: 'pytest' },
              argsText: '{"command":"pytest"}',
              completedAt: 1700000000,
              toolCallId: 'call-term-1',
              toolName: 'terminal',
              type: 'tool-call'
            }
          ],
          pending: false,
          role: 'assistant',
          timestamp: 1700000000
        }
      ]
    })

    const updateSessionState = vi.fn((sid: string, updater: (state: any) => any) => {
      const prev = $sessionStates.get()[sid]

      if (!prev) {return}
      const next = updater(prev)

      if (next !== prev) {
        publishSessionState(sid, next)
      }
    })

    const ctx = {
      deps: {
        sessionInterrupted: () => false,
        updateSessionState
      },
      event: { type: 'tool.progress' },
      payload: {
        message: 'terminal command running (40s elapsed)',
        name: 'terminal',
        percent: null,
        progress: 40,
        tool_id: 'call-term-1',
        total: null
      },
      sessionId: RUNTIME
    } as unknown as GatewayEventContext

    expect(handleToolProgressEvent(ctx)).toBe(true)

    const updated = $sessionStates.get()[RUNTIME]
    expect(updated?.busy).toBe(true)
    expect(updated?.lastActivityDescription).toBe('terminal command running (40s elapsed)')
    expect(updated?.messages[0]?.pending).toBe(true)
    const part = updated?.messages[0]?.parts[0]
    expect(part?.type).toBe('tool-call')

    if (part?.type === 'tool-call') {
      expect(part.completedAt).toBeUndefined()
    }

    // tool.complete clears lastActivityDescription
    const completeCtx = {
      ...ctx,
      event: { type: 'tool.complete' }
    } as unknown as GatewayEventContext

    expect(handleToolProgressEvent(completeCtx)).toBe(false)
    expect($sessionStates.get()[RUNTIME]?.lastActivityDescription).toBeNull()
  })
})
