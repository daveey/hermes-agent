import assert from 'node:assert/strict'

import { beforeEach, test } from 'vitest'

import { evictConnectionCaches } from './connection-caches'
import { clearRegistrySessionRowsCache, mergeRegistrySessionRows } from './profile-session-routing'

beforeEach(() => {
  clearRegistrySessionRowsCache()
})

test('registry SWR preserves connected gateway rows across transient ECONNRESET and 500 refreshes', async () => {
  const sources = [
    {
      connectionId: 'hermes-hub',
      kind: 'remote' as const,
      backendId: 'hub-install',
      backends: [{ descriptor: 'hub-desc', profileLabel: 'default' }]
    }
  ]

  const params = new URLSearchParams({ limit: '50', offset: '0', profile: 'all' })

  let mode: 'healthy-v1' | 'econnreset' | 'http-500' | 'empty-with-errors' | 'healthy-v2' = 'healthy-v1'

  const fetchPage = async () => {
    if (mode === 'healthy-v1') {
      return {
        sessions: [
          { id: 'hub-1', last_active: 200, profile: 'default' },
          { id: 'hub-2', last_active: 150, profile: 'bb-tuner' }
        ],
        total: 2,
        profile_totals: { default: 1, 'bb-tuner': 1 }
      }
    }

    if (mode === 'econnreset') {
      throw Object.assign(new Error('read ECONNRESET'), { code: 'ECONNRESET' })
    }

    if (mode === 'http-500') {
      throw Object.assign(new Error('500: Internal Server Error'), { statusCode: 500 })
    }

    if (mode === 'empty-with-errors') {
      return {
        sessions: [],
        total: 0,
        profile_totals: {},
        errors: [{ profile: 'default', error: 'ControlPlaneError: Connection refused' }]
      }
    }

    return {
      sessions: [{ id: 'hub-3', last_active: 300, profile: 'default' }],
      total: 1,
      profile_totals: { default: 1 }
    }
  }

  const runMerge = async () => {
    const merged: unknown[] = [{ id: 'local-1', last_active: 100, profile: 'default' }]
    const profileTotals: Record<string, number> = { default: 1 }

    const added = await mergeRegistrySessionRows(sources, params, fetchPage, merged, profileTotals, {
      primaryBackendId: 'local-install'
    })

    return { merged, total: 1 + added }
  }

  const first = await runMerge()

  assert.deepEqual(
    first.merged.map(s => [(s as { id: string }).id, (s as { connection_id?: string }).connection_id ?? null]),
    [
      ['local-1', null],
      ['hub-1', 'hermes-hub'],
      ['hub-2', 'hermes-hub']
    ]
  )
  assert.equal(first.total, 3)

  mode = 'econnreset'
  const duringReset = await runMerge()

  assert.deepEqual(
    duringReset.merged.map(s => [(s as { id: string }).id, (s as { connection_id?: string }).connection_id ?? null]),
    [
      ['local-1', null],
      ['hub-1', 'hermes-hub'],
      ['hub-2', 'hermes-hub']
    ]
  )
  assert.equal(duringReset.total, 3)

  mode = 'http-500'
  const during500 = await runMerge()

  assert.deepEqual(
    during500.merged.map(s => (s as { id: string }).id),
    ['local-1', 'hub-1', 'hub-2']
  )

  mode = 'empty-with-errors'
  const duringCpRestart = await runMerge()

  assert.deepEqual(
    duringCpRestart.merged.map(s => (s as { id: string }).id),
    ['local-1', 'hub-1', 'hub-2']
  )

  mode = 'healthy-v2'
  const recovered = await runMerge()

  assert.deepEqual(
    recovered.merged.map(s => [(s as { id: string }).id, (s as { connection_id?: string }).connection_id ?? null]),
    [
      ['local-1', null],
      ['hub-3', 'hermes-hub']
    ]
  )

  evictConnectionCaches('hermes-hub')
  mode = 'econnreset'
  const afterEvict = await runMerge()

  assert.deepEqual(
    afterEvict.merged.map(s => (s as { id: string }).id),
    ['local-1']
  )
})
