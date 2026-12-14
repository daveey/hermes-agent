import { beforeEach, describe, expect, it } from 'vitest'

import type { ClientSessionState } from '@/app/types'
import { $messages, setMessages } from '@/store/session'

import { paintWarmEntryIfProven } from './provisional-transcript'
import { createPersistedDisplayTranscriptProvenance } from './transcript-provenance'

describe('paintWarmEntryIfProven', () => {
  const sampleMessages = [
    { id: 'u1', parts: [{ text: 'hello', type: 'text' as const }], role: 'user' as const },
    { id: 'a1', parts: [{ text: 'world', type: 'text' as const }], role: 'assistant' as const }
  ]

  beforeEach(() => {
    setMessages([])
  })

  it('paints a proven warm unlisted session via ownerRoute without a sidebar row', () => {
    const state = {
      messages: sampleMessages,
      transcriptProvenance: createPersistedDisplayTranscriptProvenance({
        lineageRootId: null,
        scope: { connectionId: 'hermes-hub', profile: 'default' },
        storedSessionId: 'lane_session_midas'
      })
    } as ClientSessionState

    const painted = paintWarmEntryIfProven(
      { state },
      false,
      undefined,
      { connectionId: 'hermes-hub', mode: 'remote', profile: 'default' },
      'hermes-hub',
      'lane_session_midas'
    )

    expect(painted).toBe(true)
    expect($messages.get()).toEqual(sampleMessages)
  })

  it('does not paint an unlisted session when ownerRoute is absent', () => {
    const state = {
      messages: sampleMessages,
      transcriptProvenance: createPersistedDisplayTranscriptProvenance({
        lineageRootId: null,
        scope: { connectionId: 'hermes-hub', profile: 'default' },
        storedSessionId: 'lane_session_midas'
      })
    } as ClientSessionState

    const painted = paintWarmEntryIfProven({ state }, false, undefined, undefined, 'hermes-hub', 'lane_session_midas')

    expect(painted).toBe(false)
    expect($messages.get()).toEqual([])
  })

  it('does not paint an unlisted branched session whose provenance carries a non-null lineageRootId', () => {
    const state = {
      messages: sampleMessages,
      transcriptProvenance: createPersistedDisplayTranscriptProvenance({
        lineageRootId: 'root-1',
        scope: { connectionId: 'hermes-hub', profile: 'default' },
        storedSessionId: 'branch-child'
      })
    } as ClientSessionState

    const painted = paintWarmEntryIfProven(
      { state },
      false,
      undefined,
      { connectionId: 'hermes-hub', mode: 'remote', profile: 'default' },
      'hermes-hub',
      'branch-child'
    )

    expect(painted).toBe(false)
    expect($messages.get()).toEqual([])
  })

  it('does not paint when warm state has no persisted-display provenance', () => {
    const state = { messages: sampleMessages } as ClientSessionState

    const painted = paintWarmEntryIfProven(
      { state },
      false,
      undefined,
      { connectionId: 'hermes-hub', mode: 'remote', profile: 'default' },
      'hermes-hub',
      'lane_session_midas'
    )

    expect(painted).toBe(false)
    expect($messages.get()).toEqual([])
  })
})
