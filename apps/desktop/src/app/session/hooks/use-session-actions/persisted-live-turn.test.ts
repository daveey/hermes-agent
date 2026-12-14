import { expect, it } from 'vitest'

import { type ChatMessage, chatMessageText, toChatMessages } from '@/lib/chat-messages'
import type { SessionMessage, SessionResumeResult } from '@/types/hermes'

import { mergeLiveAssistantRun } from './live-turn-remainder'
import { reconcilePersistedLiveTurn } from './persisted-live-turn'

const tool = (id: string) => ({
  type: 'tool-call' as const,
  toolCallId: id,
  toolName: 'terminal',
  args: {},
  argsText: '{}'
})

const assistant = (id: string, text: string): ChatMessage => ({
  id,
  role: 'assistant',
  parts: [{ type: 'text', text }]
})

it('reconciles reordered interim rounds across advancing durable syncs without duplicate commentary or tools', () => {
  const rows: SessionMessage[] = [
    { id: 1, role: 'user', content: 'Inspect scaler' },
    {
      id: 2,
      role: 'assistant',
      content: 'Scaler is on.',
      tool_calls: [{ id: 'a', type: 'function', function: { name: 'terminal', arguments: '{}' } }]
    },
    { id: 3, role: 'tool', content: 'ok', tool_call_id: 'a' },
    {
      id: 4,
      role: 'assistant',
      content: 'The scaler logs.',
      tool_calls: [{ id: 'b', type: 'function', function: { name: 'terminal', arguments: '{}' } }]
    },
    { id: 5, role: 'tool', content: 'ok', tool_call_id: 'b' }
  ]

  const projection: Pick<SessionResumeResult, 'inflight' | 'queued' | 'session_id'> = {
    session_id: 'runtime',
    inflight: {
      user: 'Inspect scaler',
      assistant: 'Scaler is on.\n\nThe scaler logs.\n\nStill inspecting.',
      streaming: true
    }
  }

  let current: ChatMessage[] = [
    toChatMessages(rows)[0],
    {
      ...assistant('interim-a', ''),
      interim: true,
      parts: [
        { type: 'reasoning', text: 'Thinking' },
        { type: 'text', text: 'Scaler is on.' },
        { ...tool('a'), timestamp: 100, completedAt: 125 }
      ]
    },
    { ...assistant('interim-b', ''), interim: true, parts: [{ type: 'text', text: 'The scaler logs.' }, tool('b')] },
    {
      ...assistant('running', 'Still inspecting.'),
      pending: true,
      parts: [{ type: 'text', text: 'Still inspecting.' }, tool('c')]
    }
  ]

  for (const count of [3, 3, 5, 5, 5]) {
    current = reconcilePersistedLiveTurn(
      toChatMessages(rows.slice(0, count)),
      current,
      rows.slice(0, count),
      projection
    )!
    expect(current).not.toBeNull()
    const parts = current.flatMap(row => row.parts)
    expect(parts.filter(part => part.type === 'tool-call').map(part => part.toolCallId)).toEqual(['a', 'b', 'c'])
    expect(parts.find(part => part.type === 'tool-call' && part.toolCallId === 'a')).toMatchObject({
      timestamp: 100,
      completedAt: 125
    })

    if (count === 5) {
      const text = current.map(chatMessageText).join('\n')
      expect(text.match(/Scaler is on\./g)).toHaveLength(1)
      expect(text.match(/The scaler logs\./g)).toHaveLength(1)
      expect(text.match(/Still inspecting\./g)).toHaveLength(1)
      const hydrated = toChatMessages(rows)
      const stable = reconcilePersistedLiveTurn(hydrated, current, rows, projection)!
      expect(reconcilePersistedLiveTurn(hydrated, stable, rows, projection)).toEqual(stable)
    }
  }
})

it('does not append the same non-prefix projected occurrence again on each sync', () => {
  const projected = [{ ...assistant('snapshot', 'Projected commentary'), pending: false }]
  let current = [assistant('local', 'Unrelated local commentary')]
  current = mergeLiveAssistantRun(projected, current)
  expect(current).toHaveLength(2)

  for (let tick = 0; tick < 4; tick++) {
    expect(mergeLiveAssistantRun(projected, current)).toEqual(current)
  }
})

it('advances one projected occurrence beside unrelated local commentary without accumulating stale versions', () => {
  const rows: SessionMessage[] = [{ id: 1, role: 'user', content: 'Go' }]
  let current = [toChatMessages(rows)[0], assistant('local', 'Unrelated local commentary')]

  for (const text of ['Projected commentary', 'Projected commentary grows', 'Projected commentary grows again']) {
    const projection = {
      session_id: 'runtime',
      inflight: { user: 'Go', assistant: text, streaming: true }
    }

    current = reconcilePersistedLiveTurn(toChatMessages(rows), current, rows, projection)!
    expect(current.filter(message => message.id === 'assistant-stream-runtime')).toHaveLength(1)
    expect(current.map(chatMessageText)).toEqual(['Go', 'Unrelated local commentary', text])
    const stable = reconcilePersistedLiveTurn(current.slice(0, 1), current, rows, projection)!
    expect(reconcilePersistedLiveTurn(stable.slice(0, 1), stable, rows, projection)).toEqual(stable)
  }
})

it('keeps unchanged live rows and their clocks across repeated syncs of the same snapshot', () => {
  const rows: SessionMessage[] = [{ id: 1, role: 'user', content: 'Go' }]

  const projection: Pick<SessionResumeResult, 'inflight' | 'queued' | 'session_id'> = {
    session_id: 'runtime',
    inflight: { user: 'Go', assistant: 'Working.', streaming: true }
  }

  const live: ChatMessage = {
    ...assistant('assistant-stream-runtime', ''),
    pending: true,
    parts: [{ type: 'text', text: 'Working.', timestamp: 5, completedAt: 6 }]
  }

  let current = [toChatMessages(rows)[0], live]

  for (let tick = 0; tick < 3; tick++) {
    current = reconcilePersistedLiveTurn(toChatMessages(rows), current, rows, projection)!
    expect(current.map(chatMessageText).join('\n').match(/Working\./g)).toHaveLength(1)
  }

  expect(current.flatMap(row => row.parts).find(part => part.type === 'text' && part.text === 'Working.')).toMatchObject({
    timestamp: 5,
    completedAt: 6
  })
})
