import { describe, expect, it } from 'vitest'

import {
  evaluateVersionHandshake,
  EXPECTED_API_PROTOCOL_VERSION,
  formatVersionMismatchMessage
} from './protocol-handshake'

describe('protocol handshake', () => {
  it('returns null when protocol version and branch match', () => {
    const res = evaluateVersionHandshake(
      {
        ok: true,
        api_protocol_version: EXPECTED_API_PROTOCOL_VERSION,
        git_branch: 'main',
        git_sha: 'abcdef123456'
      },
      { localBranch: 'main' }
    )

    expect(res).toBeNull()
  })

  it('flags protocol mismatch when Hub omits api_protocol_version (legacy backend)', () => {
    const res = evaluateVersionHandshake(
      {
        ok: true,
        commit: '1b378db032c'
      },
      { localBranch: 'main' }
    )

    expect(res).not.toBeNull()
    expect(res?.reason).toBe('protocol')
    expect(res?.localLabel).toBe(`main (v${EXPECTED_API_PROTOCOL_VERSION})`)
    expect(res?.remoteLabel).toBe('legacy@1b378db0')
    expect(formatVersionMismatchMessage(res!)).toBe(
      `Desktop (main (v${EXPECTED_API_PROTOCOL_VERSION})) and Hub (legacy@1b378db0) version mismatch — rebuild/sync before trusting status`
    )
  })

  it('flags branch mismatch when protocol matches but git branches differ', () => {
    const res = evaluateVersionHandshake(
      {
        ok: true,
        api_protocol_version: EXPECTED_API_PROTOCOL_VERSION,
        git_branch: 'realign/upstream-v2'
      },
      { localBranch: 'main' }
    )

    expect(res).not.toBeNull()
    expect(res?.reason).toBe('branch')
    expect(formatVersionMismatchMessage(res!)).toContain('Desktop (main (v2)) and Hub (realign/upstream-v2 (v2))')
  })

  it('ignores branch check when either side is detached HEAD or unknown', () => {
    const res = evaluateVersionHandshake(
      {
        ok: true,
        api_protocol_version: EXPECTED_API_PROTOCOL_VERSION,
        git_branch: 'HEAD'
      },
      { localBranch: 'main' }
    )

    expect(res).toBeNull()
  })

  it('returns null when health payload is missing or not ok', () => {
    expect(evaluateVersionHandshake(null)).toBeNull()
    expect(evaluateVersionHandshake(undefined)).toBeNull()
    expect(evaluateVersionHandshake({})).toBeNull()
    expect(evaluateVersionHandshake({ ok: false })).toBeNull()
  })
})
