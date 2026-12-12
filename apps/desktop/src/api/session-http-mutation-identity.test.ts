import { expect, test } from 'vitest'

import {
  createSessionMutationClient,
  isRetryableSidebarFlagPatch
} from '../../../shared/src/session-http-mutations'

const key = (field: string, value: unknown) => JSON.stringify([{ connectionId: null, profile: 'p' }, 's', 'PATCH', { [field]: value }])

// N101: A:X (lost ACK) -> B:Y (acknowledged) -> A:X must read a fresh precondition; the retained
// A identity is superseded by B's committed revision. B2-22: definitive refusals drop the identity.
test.each([
  ['an acknowledged write on the same session', async (mutate: ReturnType<typeof createSessionMutationClient>, read: () => Promise<any>) => {
    await mutate(key('hidden', true), read, async () => 'ok')
  }],
  ...['unknown_execution', 'not_found', 'mutation_identity_required'].map(reason => [`a definitive ${reason} refusal`,
    async (mutate: ReturnType<typeof createSessionMutationClient>, read: () => Promise<any>) => {
      await expect(mutate(key('title', 'A'), read, async () => { throw new Error(`409 ${reason}`) })).rejects.toThrow(reason)
    }] as const)
] as const)('%s retires the retained ambiguous identity', async (_label, intervene) => {
  const mutate = createSessionMutationClient()
  let revision = 7
  const read = async () => ({ session_id: 's', exists: true, runtime_revision: revision, runtime_generation: 1 })
  const sent: number[] = []
  await expect(mutate(key('title', 'A'), read, async id => { sent.push(id.expected_revision); throw new Error('timeout') })).rejects.toThrow('timeout')
  revision = 8
  await intervene(mutate, read)
  revision = 9
  await mutate(key('title', 'A'), read, async id => { sent.push(id.expected_revision); return 'ok' })
  expect(sent).toEqual([7, 9])
})

test('a retained identity on another session survives an acknowledged write', async () => {
  const mutate = createSessionMutationClient()
  let revision = 3
  const read = async () => ({ session_id: 'x', exists: true, runtime_revision: revision, runtime_generation: 1 })
  const other = JSON.stringify([{ connectionId: null, profile: 'p' }, 'other', 'PATCH', { title: 'A' }])
  const sent: number[] = []
  await expect(mutate(other, read, async id => { sent.push(id.expected_revision); throw new Error('timeout') })).rejects.toThrow('timeout')
  revision = 4
  await mutate(key('hidden', true), read, async () => 'ok')
  await mutate(other, read, async id => { sent.push(id.expected_revision); return 'ok' })
  expect(sent).toEqual([3, 3])
})

test('concurrent mark-read and archive on the same session serialize without revision_conflict', async () => {
  const mutate = createSessionMutationClient()
  let revision = 3
  const read = async () => ({ session_id: 's', exists: true, runtime_revision: revision, runtime_generation: 2 })
  const seen: Array<{ op: string; expected: number }> = []
  let releaseMarkRead!: () => void
  const markReadGate = new Promise<void>(resolve => { releaseMarkRead = resolve })

  const markReadKey = JSON.stringify([{ connectionId: null, profile: 'p' }, 's', 'PATCH', { unread: false }])
  const archiveKey = JSON.stringify([{ connectionId: null, profile: 'p' }, 's', 'PATCH', { archived: true, pinned: false }])

  const markReadPromise = mutate(markReadKey, read, async id => {
    seen.push({ op: 'unread', expected: id.expected_revision })
    await markReadGate
    if (id.expected_revision !== revision) {
      throw new Error('409 revision_conflict')
    }
    revision += 1

    return { ok: true, revision }
  })

  const archivePromise = mutate(archiveKey, read, async id => {
    seen.push({ op: 'archive', expected: id.expected_revision })
    if (id.expected_revision !== revision) {
      throw new Error('409 revision_conflict')
    }
    revision += 1

    return { ok: true, revision }
  })

  releaseMarkRead()
  const [markReadRes, archiveRes] = await Promise.all([markReadPromise, archivePromise])
  expect(markReadRes).toEqual({ ok: true, revision: 4 })
  expect(archiveRes).toEqual({ ok: true, revision: 5 })
  expect(seen).toEqual([
    { op: 'unread', expected: 3 },
    { op: 'archive', expected: 4 }
  ])
})

test('archive retries with fresh snapshot when external writer causes revision_conflict', async () => {
  const mutate = createSessionMutationClient()
  let revision = 4
  let bumpedOnce = false
  const read = async () => ({ session_id: 's', exists: true, runtime_revision: revision, runtime_generation: 3 })
  const attempts: Array<{ request_id: string; expected_revision: number }> = []
  const archiveKey = JSON.stringify([{ connectionId: null, profile: 'p' }, 's', 'PATCH', { archived: true, pinned: false }])

  const result = await mutate(
    archiveKey,
    read,
    async id => {
      attempts.push({ request_id: id.request_id, expected_revision: id.expected_revision })
      if (!bumpedOnce) {
        bumpedOnce = true
        revision = 5
        throw new Error('409 revision_conflict')
      }
      if (id.expected_revision !== revision) {
        throw new Error('409 revision_conflict')
      }
      revision += 1

      return { ok: true, archived: true, revision }
    },
    false,
    { retryOnConflict: true }
  )

  expect(result).toEqual({ ok: true, archived: true, revision: 6 })
  expect(attempts).toHaveLength(2)
  expect(attempts[0].expected_revision).toBe(4)
  expect(attempts[1].expected_revision).toBe(5)
  expect(attempts[1].request_id).not.toBe(attempts[0].request_id)
})

test('isRetryableSidebarFlagPatch allows only non-destructive sidebar flag PATCHes', () => {
  expect(isRetryableSidebarFlagPatch('PATCH', { archived: true, pinned: false })).toBe(true)
  expect(isRetryableSidebarFlagPatch('PATCH', { archived: false })).toBe(true)
  expect(isRetryableSidebarFlagPatch('PATCH', { unread: false })).toBe(true)
  expect(isRetryableSidebarFlagPatch('PATCH', { pinned: true })).toBe(true)
  expect(isRetryableSidebarFlagPatch('PATCH', { hidden: true })).toBe(true)
  expect(isRetryableSidebarFlagPatch('PATCH', { title: 'New Name' })).toBe(false)
  expect(isRetryableSidebarFlagPatch('PATCH', { archived: true, title: 'Mix' })).toBe(false)
  expect(isRetryableSidebarFlagPatch('PATCH', {})).toBe(false)
  expect(isRetryableSidebarFlagPatch('DELETE', { archived: true })).toBe(false)
})

test('equal concurrent mutations coalesce to one snapshot read and a rejected prior write does not block the next', async () => {
  const mutate = createSessionMutationClient()
  let reads = 0
  let releaseRead!: () => void
  const readGate = new Promise<void>(resolve => { releaseRead = resolve })
  const sameKey = JSON.stringify([{ connectionId: null, profile: 'p' }, 's', 'PATCH', { title: 'Same' }])

  const first = mutate(sameKey, async () => {
    reads += 1
    await readGate
    return { session_id: 's', exists: true, runtime_revision: 1, runtime_generation: 0 }
  }, async () => { throw new Error('409 revision_conflict') })
  const second = mutate(sameKey, async () => {
    reads += 1
    return { session_id: 's', exists: true, runtime_revision: 1, runtime_generation: 0 }
  }, async () => ({ ok: true }))

  releaseRead()
  await expect(first).rejects.toThrow('revision_conflict')
  await expect(second).rejects.toThrow('revision_conflict')
  expect(reads).toBe(1)

  const archiveKey = JSON.stringify([{ connectionId: null, profile: 'p' }, 's', 'PATCH', { archived: true, pinned: false }])
  const next = await mutate(archiveKey, async () => ({
    session_id: 's', exists: true, runtime_revision: 2, runtime_generation: 0
  }), async id => ({ ok: true, rev: id.expected_revision }))
  expect(next).toEqual({ ok: true, rev: 2 })
})
