import { expect, it } from 'vitest'

import { withCoveredAssistantTiming, withoutCoveredAssistantPrefix } from './coverage'
import type { ChatMessage, ChatMessagePart } from './types'

const text = (value: string): ChatMessagePart => ({ type: 'text', text: value })
const tool = (id: string): Extract<ChatMessagePart, { type: 'tool-call' }> => ({
  type: 'tool-call',
  toolCallId: id,
  toolName: 'terminal',
  args: {},
  argsText: '{}'
})
const row = (id: string, parts: ChatMessagePart[]): ChatMessage => ({ id, role: 'assistant', parts })

it('subtracts reordered persisted rounds despite reasoning and bubble boundaries, preserving new occurrences', () => {
  const stored = [row('stored', [text('Checking.'), tool('a'), text('Checking logs.'), tool('b')])]
  const reasoning: ChatMessagePart = { type: 'reasoning', text: 'Live reasoning' }
  const local = [
    row('one', [reasoning, text('Checking.'), text('Checking logs.'), tool('a')]),
    row('two', [text('Checking logs.'), tool('b'), text('Checking.')])
  ]
  expect(withoutCoveredAssistantPrefix(stored, local)).toEqual([
    row('one', [reasoning]),
    row('two', [text('Checking.')])
  ])
  expect(withoutCoveredAssistantPrefix(stored, [row('unanchored', [text('Checking.')])])).toEqual([
    row('unanchored', [text('Checking.')])
  ])
})

it('moves live tool clocks onto durable calls without replacing stored results', () => {
  const stored = [row('stored', [{ ...tool('a'), result: 'done' }])]
  const local = [row('live', [{ ...tool('a'), timestamp: 100, completedAt: 125 }])]
  const merged = withCoveredAssistantTiming(stored, local)
  expect(merged[0].parts[0]).toMatchObject({ result: 'done', timestamp: 100, completedAt: 125 })
  expect(withCoveredAssistantTiming(merged, local)).toEqual(merged)
  expect(withoutCoveredAssistantPrefix(merged, local)).toEqual([])
})
