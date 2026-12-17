/**
 * Ownership helpers for the main-process descriptor cache (`backendPool` in
 * main.ts): keyed promises for gateway connection descriptors, never process
 * handles. A dial yields at the `gateway ensure` / update-clearance awaits, so
 * a profile delete, a retirement, or a faster sibling dial can replace or
 * forget the entry underneath it. Both helpers compare by identity so the
 * loser of that race can neither evict the winner nor resurrect itself.
 */

export interface BackendDescriptorEntry {
  connectionPromise: Promise<unknown> | null
}

/** Drop a failed entry — only if it is still the installed one. */
export function forgetFailedDescriptor<TEntry extends BackendDescriptorEntry>(
  cache: Map<string, TEntry>,
  key: string,
  entry: TEntry
): void {
  if (cache.get(key) === entry) {
    cache.delete(key)
  }
}

/** Evict only the descriptor that failed, never a sibling's pending replacement. */
export async function forgetStaleDescriptor<TEntry extends BackendDescriptorEntry>(
  cache: Map<string, TEntry>, key: string, failed: unknown
): Promise<boolean> {
  const entry = cache.get(key)
  if (!entry) {return false}
  // A replacement may itself fail; that failure belongs to its own caller.
  const current = await entry.connectionPromise?.catch(() => undefined)
  if (current !== failed || cache.get(key) !== entry) {return false}

  return cache.delete(key)
}

/** Refuse to complete a dial whose entry is no longer the installed one. */
export function assertDescriptorStillOwned<TEntry extends BackendDescriptorEntry>(
  cache: Map<string, TEntry>,
  key: string,
  entry: TEntry
): void {
  if (cache.get(key) !== entry) {
    throw new Error(`Profile backend start for "${key}" was cancelled before spawn.`)
  }
}
