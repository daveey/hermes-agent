import { beforeEach, describe, expect, it, vi } from 'vitest'

import { getSessionMessages } from '@/api/sessions'

import {
  buildShortNameExcerpt,
  cleanSuggestedName,
  type SuggestRenameGateway,
  suggestSessionShortName
} from './session-rename'

vi.mock('@/api/sessions', () => ({
  getSessionMessages: vi.fn()
}))

describe('session-rename suggestion helpers', () => {
  beforeEach(() => {
    vi.mocked(getSessionMessages).mockReset()
  })

  it('filters transcript rows to user/assistant text and clips opening + latest turns', () => {
    const rows = [
      { role: 'system', row_kind: 'compaction', text: 'summary' },
      { content: 'tool output', role: 'tool' },
      ...Array.from({ length: 14 }, (_, i) => ({
        content: i === 0 ? [{ text: `turn ${i}`, type: 'text' }] : `turn ${i}`,
        role: i % 2 === 0 ? 'user' : 'assistant'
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

  it('reads messages via getSessionMessages and generates name via llm.oneshot', async () => {
    vi.mocked(getSessionMessages).mockResolvedValue({
      messages: [{ content: 'fix keybinds', role: 'user' }]
    } as never)

    const request = vi.fn(
      async (_method: string, _params?: Record<string, unknown>, _timeoutMs?: number) => ({
        text: 'Hermes Shortcuts'
      })
    )

    const title = await suggestSessionShortName(
      { request: request as SuggestRenameGateway['request'] },
      'sess-1',
      'work'
    )

    expect(title).toBe('hermes shortcuts')
    expect(getSessionMessages).toHaveBeenCalledWith('sess-1', 'work', {
      includeCompacted: true,
      limit: 20,
      order: 'latest'
    })
    expect(request).toHaveBeenCalledWith(
      'llm.oneshot',
      expect.objectContaining({
        input: 'user: fix keybinds',
        max_tokens: 128,
        profile: 'work',
        task: 'title_generation'
      }),
      45_000
    )
    expect(request.mock.calls[0]?.[1]).not.toHaveProperty('session_id')
  })

  it('strips injected control wrappers before clipping turns', () => {
    const rows = [
      {
        content: `<system-reminder>${'x'.repeat(800)}</system-reminder>\nfix aurora rename`,
        role: 'user'
      }
    ]

    expect(buildShortNameExcerpt(rows)).toBe('user: fix aurora rename')
  })

  it('retries llm.oneshot without profile on profile_mismatch (secondary connection row)', async () => {
    vi.mocked(getSessionMessages).mockResolvedValue({
      messages: [{ content: 'remote session work', role: 'user' }]
    } as never)

    const request = vi.fn(
      async (_method: string, params?: Record<string, unknown>, _timeoutMs?: number) => {
        if (params?.profile) {
          throw Object.assign(new Error('profile_mismatch'), { data: { reason: 'profile_mismatch' } })
        }

        return { text: 'remote work' }
      }
    )

    const title = await suggestSessionShortName(
      { request: request as SuggestRenameGateway['request'] },
      'sess-remote',
      'remote-only-profile'
    )

    expect(title).toBe('remote work')
    expect(request).toHaveBeenCalledTimes(2)
    expect(request.mock.calls[0]?.[1]).toHaveProperty('profile', 'remote-only-profile')
    expect(request.mock.calls[1]?.[1]).not.toHaveProperty('profile')
  })

  it('returns null without calling llm.oneshot when messages are empty', async () => {
    vi.mocked(getSessionMessages).mockResolvedValue({ messages: [] } as never)

    const request = vi.fn()

    expect(
      await suggestSessionShortName({ request: request as SuggestRenameGateway['request'] }, 'sess-empty')
    ).toBeNull()
    expect(request).not.toHaveBeenCalled()
  })
})
