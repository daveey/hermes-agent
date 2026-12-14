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
    row('one', [reasoning, text('Checking.'), tool('a')]),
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

it('keeps occurrence multiplicity: one durable prose covers one live occurrence before a shared tool', () => {
  const stored = [row('stored', [text('Checking.'), tool('a')])]
  const local = [row('live', [text('Checking.'), text('Checking.'), tool('a')])]
  expect(withoutCoveredAssistantPrefix(stored, local)).toEqual([row('live', [text('Checking.')])])
})

it('does not cover prose or transfer its clocks across an unpersisted live tool', () => {
  const stored = [row('stored', [text('Checking.'), tool('a')])]
  const commentary = { ...text('Checking.'), timestamp: 99, completedAt: 100 }
  const local = [row('live', [commentary, tool('unpersisted'), tool('a')])]
  expect(withoutCoveredAssistantPrefix(stored, local)).toEqual([
    row('live', [commentary, tool('unpersisted')])
  ])
  expect(withCoveredAssistantTiming(stored, local)).toEqual(stored)
})

it('does not cover prose from another tool-delimited segment', () => {
  const stored = [row('stored', [text('Checking.'), tool('a'), text('Done.'), tool('b')])]
  // Live "Checking." sits between a and b; durable only has it before a.
  const local = [row('live', [tool('a'), text('Checking.'), tool('b')])]
  expect(withoutCoveredAssistantPrefix(stored, local)).toEqual([row('live', [text('Checking.')])])
})

it('transfers prose clocks only from proven occurrences, not equal text across a tool boundary', () => {
  const stored = [row('stored', [text('Checking.'), tool('a'), text('Checking.'), tool('b')])]

  const local = [
    row('live', [
      { ...text('Checking.'), timestamp: 10, completedAt: 11 },
      tool('a'),
      { ...text('Checking.'), timestamp: 20, completedAt: 21 },
      tool('b')
    ])
  ]

  const merged = withCoveredAssistantTiming(stored, local)
  expect(merged[0].parts[0]).toMatchObject({ timestamp: 10, completedAt: 11 })
  expect(merged[0].parts[2]).toMatchObject({ timestamp: 20, completedAt: 21 })

  const unrelated = withCoveredAssistantTiming(
    [row('stored', [text('Checking.'), tool('a')])],
    [row('live', [tool('a'), { ...text('Checking.'), timestamp: 99, completedAt: 100 }])]
  )

  expect(unrelated[0].parts[0].timestamp).toBeUndefined()
})
