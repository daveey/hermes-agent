export interface SessionMutationSnapshot {
  session_id: string
  exists: boolean
  runtime_revision: number
  runtime_generation: number | null
}

export interface SessionMutationIdentity {
  request_id: string
  expected_revision: number
  expected_generation?: number
}

export interface SessionMutationOptions {
  /** Re-read the mutation snapshot and retry on `revision_conflict` / `stale_generation`.
   *  Enable only for non-destructive, idempotent sidebar flag flips (archive/pin/hide/unread)
   *  where a concurrent turn or mark-read advancing the revision should not fail the user's click. */
  retryOnConflict?: boolean
  maxConflictRetries?: number
}

const SIDEBAR_FLAG_KEYS = new Set(['archived', 'pinned', 'hidden', 'unread'])

/** True when an HTTP PATCH only flips non-destructive sidebar flags (`archived`, `pinned`,
 *  `hidden`, `unread`) and can safely re-read `/mutation-snapshot` and retry on `revision_conflict`. */
export function isRetryableSidebarFlagPatch(
  method: string,
  payload: Record<string, unknown>
): boolean {
  if (method !== 'PATCH') {
    return false
  }

  const keys = Object.keys(payload)

  return keys.length > 0 && keys.every(key => SIDEBAR_FLAG_KEYS.has(key))
}

/** Keep an ambiguous write's identity until the same intent is acknowledged.
 * Keys include the captured destination and payload; neither retries nor a
 * profile switch may silently refresh the precondition of a possibly committed edit.
 * A key is a JSON array whose first two entries are the destination scope and the session id:
 * - Concurrent mutations for the same `(scope, sessionId)` are serialized so an automatic
 *   `unread: false` on row select does not race with an immediate `archived: true` click.
 * - An acknowledged write retires that session's other retained identities (their revision is
 *   superseded, so replaying them could only conflict or return a stale receipt).
 */
export function createSessionMutationClient() {
  const pending = new Map<string, Promise<SessionMutationIdentity>>()
  const inFlight = new Map<string, Promise<unknown>>()
  const ownerTails = new Map<string, Promise<void>>()

  return async function mutate<T>(key: string, read: () => Promise<SessionMutationSnapshot>,
    send: (identity: SessionMutationIdentity) => Promise<T>, importing = false,
    options?: SessionMutationOptions): Promise<T> {
    const active = inFlight.get(key)
    if (active) {
      return active as Promise<T>
    }
    const owner = sessionOwner(key)
    const run = async (): Promise<T> => {
      const maxRetries = options?.retryOnConflict ? (options.maxConflictRetries ?? 2) : 0
      for (let attempt = 0; ; attempt += 1) {
        let prepared = pending.get(key)
        if (!prepared) {
          prepared = read().then(snapshot => {
            if (typeof snapshot?.exists !== 'boolean' || !Number.isSafeInteger(snapshot.runtime_revision)
              || snapshot.runtime_revision < 0 || (!importing && !snapshot.exists)
              || (snapshot.exists && (!Number.isSafeInteger(snapshot.runtime_generation) || snapshot.runtime_generation! < 0))) {
              throw new Error('Session mutation snapshot unavailable; refresh before trying again')
            }
            return { request_id: randomUuid(), expected_revision: snapshot.runtime_revision,
              ...(snapshot.exists ? { expected_generation: snapshot.runtime_generation! } : {}) }
          })
          pending.set(key, prepared)
        }
        let identity: SessionMutationIdentity
        try { identity = await prepared } catch (error) { pending.delete(key); throw error }
        try {
          const result = await send(identity)
          for (const other of [...pending.keys()]) { if (other === key || (owner && sessionOwner(other) === owner)) { pending.delete(other) } }
          return result
        } catch (error) {
          const message = String(error)
          // These responses definitively rejected the write. Drop the rejected identity;
          // non-destructive sidebar flag flips may re-read the fresh revision and retry.
          if (/revision_conflict|stale_generation|permission_denied|profile_mismatch|invalid_params|admission_conflict|session_busy|retained_receipts|runtime_coordination_required|unknown_execution|not_found|mutation_identity_required/.test(message)) {
            pending.delete(key)
          }
          if (attempt < maxRetries && /revision_conflict|stale_generation/.test(message)) {
            continue
          }
          throw error
        }
      }
    }

    const execute = (async (): Promise<T> => {
      if (!owner) {
        return run()
      }
      const prev = ownerTails.get(owner) ?? Promise.resolve()
      let release!: () => void
      const gate = new Promise<void>(resolve => { release = resolve })
      const tail = prev.then(() => gate)
      ownerTails.set(owner, tail)
      await prev
      try {
        return await run()
      } finally {
        release()
        if (ownerTails.get(owner) === tail) {
          ownerTails.delete(owner)
        }
      }
    })()

    inFlight.set(key, execute)
    try {
      return await execute
    } finally {
      if (inFlight.get(key) === execute) {
        inFlight.delete(key)
      }
    }
  }
}

/** A v4 UUID on every origin, the one id minter for renderer and plugin code. `crypto.randomUUID`
 * exists only in secure contexts, so a Webapp opened over plain HTTP from another machine has none. */
export function randomUuid(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  const bytes = new Uint8Array(16)
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    crypto.getRandomValues(bytes)
  } else {
    for (let index = 0; index < bytes.length; index += 1) {
      bytes[index] = Math.floor(Math.random() * 256)
    }
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

function sessionOwner(key: string): string | null {
  try {
    const parsed = JSON.parse(key)
    return Array.isArray(parsed) && parsed.length > 2 ? JSON.stringify(parsed.slice(0, 2)) : null
  } catch { return null }
}
