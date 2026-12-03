import { describe, expect, it, vi } from 'vitest'

import {
  buildShortNameExcerpt,
  cleanSuggestedName,
  type SuggestRenameGateway,
  suggestSessionShortName
} from './session-rename'

describe('session-rename suggestion helpers', () => {
  it('filters transcript rows to user/assistant text and clips opening + latest turns', () => {
    const rows = [
      { role: 'system', row_kind: 'compaction', text: 'summary' },
      { role: 'tool', row_kind: 'message', text: 'tool output' },
      ...Array.from({ length: 14 }, (_, i) => ({
        role: i % 2 === 0 ? 'user' : 'assistant',
        row_kind: 'message',
        text: `turn ${i}`
      }))
    ]

    const lines = buildShortNameExcerpt(rows).split('\n')

    expect(lines.slice(0, 4)).toEqual(['user: turn 0', 'assistant: turn 1', 'user: turn 2', 'assistant: turn 3'])
    expect(lines[4]).toBe('…')
    expect(lines.at(-1)).toBe('assistant: turn 13')
  })

  it('cleans plain text and JSON titles into lowercase 5-word max names', () => {
    expect(cleanSuggestedName('"Hermes Shortcuts."')).toBe('hermes shortcuts')
    expect(cleanSuggestedName('{"title": "Vast GPU Cleanup"}')).toBe('vast gpu cleanup')
    expect(cleanSuggestedName('one two three four five six seven')).toBe('one two three four five')
    expect(cleanSuggestedName('   ')).toBeNull()
  })

  it('reads transcript via session.transcript and generates name via llm.oneshot', async () => {
    const request = vi.fn(async (method: string) => {
      if (method === 'session.transcript') {
        return { rows: [{ role: 'user', row_kind: 'message', text: 'fix keybinds' }] }
      }

      return { text: 'Hermes Shortcuts' }
    })

    const title = await suggestSessionShortName({ request: request as SuggestRenameGateway['request'] }, 'sess-1', 'work')

    expect(title).toBe('hermes shortcuts')
    expect(request).toHaveBeenNthCalledWith(
      1,
      'session.transcript',
      { limit: 20, order: 'latest', profile: 'work', session_id: 'sess-1' },
      15_000
    )
    expect(request).toHaveBeenNthCalledWith(
      2,
      'llm.oneshot',
      expect.objectContaining({
        input: 'user: fix keybinds',
        max_tokens: 128,
        profile: 'work',
        task: 'title_generation'
      }),
      45_000
    )
  })

  it('returns null without calling llm.oneshot when transcript is empty', async () => {
    const request = vi.fn(async () => ({ rows: [] }))

    expect(await suggestSessionShortName({ request: request as SuggestRenameGateway['request'] }, 'sess-empty')).toBeNull()
    expect(request).toHaveBeenCalledTimes(1)
  })
})
