/** Drop foreign registry sources whose sidebar groups are already hydrated by project trees. */
export function excludeRegistrySessionSources<T extends { connectionId: string }>(
  sources: T[],
  searchParams: URLSearchParams
): T[] {
  const raw = (searchParams.get('exclude_registry_connections') || '').trim()

  if (!raw || sources.length === 0) {
    return sources
  }

  const excluded = new Set(
    raw
      .split(',')
      .map(id => id.trim())
      .filter(Boolean)
  )

  if (excluded.size === 0) {
    return sources
  }

  return sources.filter(source => !excluded.has(source.connectionId))
}

/** Fan out the batched /sidebar slices: skip tree-hydrated foreign gateways only
 *  for `recents` (covered by foreign project trees), while preserving every
 *  pooled source for `cron` and `messaging` because project trees omit them. */
export function fetchSidebarSessionSlicesWithExclusions<TSource extends { connectionId: string }, TResult>(
  pooledSources: TSource[],
  searchParams: URLSearchParams,
  slices: { cron: URLSearchParams; messaging: URLSearchParams; recents: URLSearchParams },
  fetchSlice: (sliceParams: URLSearchParams, sources: TSource[]) => Promise<TResult>
): Promise<[TResult, TResult, TResult]> {
  const recentsSources = excludeRegistrySessionSources(pooledSources, searchParams)

  return Promise.all([
    fetchSlice(slices.recents, recentsSources),
    fetchSlice(slices.cron, pooledSources),
    fetchSlice(slices.messaging, pooledSources)
  ])
}
