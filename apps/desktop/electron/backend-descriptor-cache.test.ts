import { describe, expect, it } from 'vitest'

import { assertDescriptorStillOwned, forgetFailedDescriptor, forgetStaleDescriptor } from './backend-descriptor-cache'

// The descriptor cache never owns a process: an entry is a promise for a
// gateway descriptor. Two invariants keep concurrent dials and profile
// mutations honest around the `gateway ensure` await.

describe('backend descriptor cache ownership', () => {
  it('two stale ticket failures cannot evict a replacement dial', async () => {
    const failed = { gatewayEndpoint: { instance_id: 'old' } }
    const fresh = { gatewayEndpoint: { instance_id: 'new' } }
    const cache = new Map([['conn:local::default', { connectionPromise: Promise.resolve(failed) }]])
    expect(await forgetStaleDescriptor(cache, 'conn:local::default', failed)).toBe(true)
    let resolve!: (value: typeof fresh) => void
    const replacement = { connectionPromise: new Promise<typeof fresh>(done => {resolve = done}) }
    cache.set('conn:local::default', replacement)
    const lateFailure = forgetStaleDescriptor(cache, 'conn:local::default', failed)
    assertDescriptorStillOwned(cache, 'conn:local::default', replacement)
    resolve(fresh)
    expect(await lateFailure).toBe(false)
    expect(cache.get('conn:local::default')).toBe(replacement)
    expect(await forgetStaleDescriptor(cache, 'conn:local::default', fresh)).toBe(true)
  })

  it('a late dial failure forgets only its own entry, never a newer descriptor installed under the same key', () => {
    const cache = new Map<string, { connectionPromise: Promise<unknown> | null }>()
    const stale = { connectionPromise: Promise.reject(new Error('first dial died')) }
    const fresh = { connectionPromise: Promise.resolve({ baseUrl: 'http://127.0.0.1:1' }) }

    stale.connectionPromise.catch(() => undefined)
    cache.set('research', stale)
    // A retire + re-dial raced ahead of the stale rejection.
    cache.set('research', fresh)

    forgetFailedDescriptor(cache, 'research', stale)

    expect(cache.get('research')).toBe(fresh)

    forgetFailedDescriptor(cache, 'research', fresh)

    expect(cache.has('research')).toBe(false)
  })

  it('a dial whose entry was forgotten mid-flight (profile delete, retirement) refuses to hand back a descriptor', () => {
    const cache = new Map<string, { connectionPromise: Promise<unknown> | null }>()
    const entry = { connectionPromise: null }

    cache.set('research', entry)
    expect(() => assertDescriptorStillOwned(cache, 'research', entry)).not.toThrow()

    // Profile delete lands while `gateway ensure` is still running.
    cache.delete('research')

    expect(() => assertDescriptorStillOwned(cache, 'research', entry)).toThrow(/cancelled/)

    // A replacement installed by a newer caller is not ours either.
    cache.set('research', { connectionPromise: null })

    expect(() => assertDescriptorStillOwned(cache, 'research', entry)).toThrow(/cancelled/)
  })
})
