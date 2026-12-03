import { describe, expect, it } from 'vitest'

import { cacheHitLabel, contextBarLabel, tokensPerSecondLabel, usageContextLabel } from '@/lib/statusbar'

const base = { calls: 0, input: 0, output: 0, total: 0 }

describe('statusbar usage readouts', () => {
  it('paints the backend cache-hit and throughput fields, and stays blank when they are absent', () => {
    // The backend omits both fields (rather than sending 0) when it has no data
    // — a provider with no cache reads, or a session before its first call.
    expect(cacheHitLabel(base)).toBe('')
    expect(tokensPerSecondLabel(base)).toBe('')

    expect(cacheHitLabel({ ...base, cache_hit_pct: 87 })).toBe('87%')
    expect(tokensPerSecondLabel({ ...base, avg_tps: 41.6 })).toBe('42 t/s')
  })

  it('clamps negative context_used and context_percent so stale payloads never render ~-37.7k or -14%', () => {
    const staleNegative = {
      ...base,
      context_estimated: true,
      context_max: 272_000,
      context_percent: -14,
      context_used: -37_700
    }

    expect(usageContextLabel(staleNegative)).toBe('~0/272k')
    expect(contextBarLabel(staleNegative)).toBe('[░░░░░░░░░░] ~0%')
  })
})
