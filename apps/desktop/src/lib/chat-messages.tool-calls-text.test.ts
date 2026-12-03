import { describe, expect, it } from 'vitest'

import type { SessionMessage } from '@/types/hermes'

import { extractTextEncodedToolCalls, toChatMessages } from './chat-messages/hydration'

describe('text-encoded [tool_calls] worker transcript hydration', () => {
  it('converts assistant [tool_calls] JSON payload into structured tool-call parts', () => {
    const raw =
      '[tool_calls] [{"id":"call_b0916d2c4024440aae1da5a5c5943dfa","type":"function","function":{"name":"terminal","arguments":"{\\"command\\":\\"git status\\"}"}}]'

    const hydrated = toChatMessages([
      {
        role: 'assistant',
        content: raw,
        timestamp: 100
      } as SessionMessage
    ])

    expect(hydrated).toHaveLength(1)
    expect(hydrated[0].parts.some(part => part.type === 'text')).toBe(false)
    expect(hydrated[0].parts).toEqual([
      expect.objectContaining({
        type: 'tool-call',
        toolCallId: 'call_b0916d2c4024440aae1da5a5c5943dfa',
        toolName: 'terminal',
        args: { command: 'git status' }
      })
    ])
  })

  it('recovers complete tool-call entries from truncated [tool_calls] payloads', () => {
    const truncated =
      '[tool_calls] [{"id":"call_1","type":"function","function":{"name":"kanban_comment","arguments":"{\\"task_id\\":\\"t_1\\",\\"body\\":\\"ok\\"}"}}, {"id":"call_2","type":"function","function":{"name":"terminal","arguments":"{\\"command\\":\\"cut off'

    const calls = extractTextEncodedToolCalls(truncated)

    expect(calls).toHaveLength(1)
    expect(calls?.[0]).toMatchObject({
      id: 'call_1',
      function: { name: 'kanban_comment' }
    })
  })

  it('leaves non-assistant messages containing [tool_calls] untouched', () => {
    const hydrated = toChatMessages([
      {
        role: 'user',
        content: '[tool_calls] [{"id":"call_u","type":"function","function":{"name":"terminal","arguments":"{}"}}]',
        timestamp: 200
      } as SessionMessage
    ])

    expect(hydrated).toHaveLength(1)
    expect(hydrated[0].role).toBe('user')
    expect(hydrated[0].parts[0]).toMatchObject({
      type: 'text',
      text: expect.stringContaining('[tool_calls]')
    })
  })

  it('pairs todo results against text-encoded assistant [tool_calls] without emitting an orphan part', () => {
    const hydrated = toChatMessages([
      {
        role: 'assistant',
        content:
          '[tool_calls] [{"id":"call_todo","type":"function","function":{"name":"todo","arguments":"{\\"todos\\":[{\\"id\\":\\"1\\",\\"content\\":\\"Ship\\",\\"status\\":\\"completed\\"}]}"}}]',
        timestamp: 300
      } as SessionMessage,
      {
        role: 'tool',
        tool_call_id: 'call_todo',
        tool_name: 'todo',
        content: '{"todos":[{"id":"1","content":"Ship","status":"completed"}]}',
        timestamp: 301
      } as SessionMessage
    ])

    expect(hydrated).toHaveLength(1)
    expect(hydrated[0].parts).toHaveLength(1)
    expect(hydrated[0].parts[0]).toMatchObject({
      type: 'tool-call',
      toolCallId: 'call_todo',
      toolName: 'todo',
      result: expect.objectContaining({
        todos: [expect.objectContaining({ id: '1', status: 'completed' })]
      })
    })
  })

  it('stops partial [tool_calls] recovery when the outer array closes before trailing non-JSON braces', () => {
    const trailing =
      '[tool_calls] [{"id":"call_1","type":"function","function":{"name":"terminal","arguments":"{}"}}, broken] {"id":"call_ignored","function":{"name":"terminal"}}'

    const calls = extractTextEncodedToolCalls(trailing)

    expect(calls).toHaveLength(1)
    expect(calls?.[0]).toMatchObject({ id: 'call_1' })
  })
})
