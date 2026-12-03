import { afterEach, describe, expect, it, vi } from 'vitest'

import { rehydrateLiveSessionStatuses, resetLiveRuntimeTracking } from '@/app/contrib/hooks/use-background-sync'
import { handleToolProgressEvent } from '@/app/session/hooks/use-message-stream/gateway-event/tools'
import type { GatewayEventContext } from '@/app/session/hooks/use-message-stream/gateway-event/types'
import { createClientSessionState } from '@/lib/chat-runtime'
import { $sessionStates, publishSessionState } from '@/store/session-states'
import { clearSessionToolProgress } from '@/store/tool-progress'

const RUNTIME = 'rt-long-tool-1'
const STORED = 'local-long-tool-1'

afterEach(() => {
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
