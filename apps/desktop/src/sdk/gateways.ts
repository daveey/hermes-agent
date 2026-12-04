import { computed } from 'nanostores'

import { $connectionsRegistry } from '@/store/connection-registry-state'

/** [daveey] Every registered gateway (id, kind, label), registry order. Token
 *  bytes and ssh details never cross into plugins. Empty on legacy
 *  profile-only Desktop builds. */
export interface PluginGateway {
  id: string
  kind: string
  label: string
}

/** Optional extra fields a caller (or registry row) may carry for gateway matching. */
export interface ResolvableGateway {
  aliases?: readonly string[]
  device?: string
  gateway?: string
  host?: string
  hostname?: string
  id: string
  kind?: string
  label?: string
  url?: string
}

export const $gateways = computed($connectionsRegistry, (registry): PluginGateway[] =>
  (registry?.connections ?? []).map(({ id, kind, label }) => ({ id, kind, label }))
)

const normGatewayName = (value: unknown): string =>
  (value == null ? '' : String(value))
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-|-$/g, '')

function hostNamesFromUrl(rawUrl: string | undefined): string[] {
  if (!rawUrl) {
    return []
  }

  try {
    const h = new URL(rawUrl).hostname.toLowerCase()

    if (!h || h === 'localhost' || h === '127.0.0.1' || h === '::1' || h === '[::1]') {
      return []
    }

    return [...new Set([normGatewayName(h.split('.')[0]), normGatewayName(h)].filter(Boolean))]
  } catch {
    return []
  }
}

function hostNamesFromSshHost(rawHost: string | undefined): string[] {
  if (!rawHost) {
    return []
  }

  const cleaned = rawHost.trim().replace(/^[^@]+@/, '').toLowerCase()

  if (!cleaned || cleaned === 'localhost' || cleaned === '127.0.0.1' || cleaned === '::1') {
    return []
  }

  return [...new Set([normGatewayName(cleaned.split('.')[0]), normGatewayName(cleaned)].filter(Boolean))]
}

function uniqueGatewayId(
  list: readonly ResolvableGateway[],
  predicate: (row: ResolvableGateway) => boolean
): null | string {
  const hits = list.filter(predicate)

  return hits.length === 1 ? hits[0].id : null
}

/** [daveey] Resolve a gateway name/alias to its registered connection id using
 *  Desktop's connection registry (id, slug, explicit gateway/alias/hostname,
 *  SSH host, URL hostname, label, and `hub`/`local` rules). Returns null on
 *  missing or ambiguous matches so callers never silently fall back. */
export function resolveGateway(gateway: string, gateways?: readonly ResolvableGateway[]): null | string {
  const g = (gateway ?? '').trim()

  if (!g) {
    return null
  }

  const rows: readonly ResolvableGateway[] = gateways === undefined ? ($connectionsRegistry.get()?.connections ?? []) : gateways
  const list = rows.filter(x => Boolean(x?.id))

  if (list.length === 0) {
    return null
  }

  const low = g.toLowerCase()
  const slug = normGatewayName(g)
  const exactId = list.find(x => x.id.toLowerCase() === low)

  if (exactId) {
    return exactId.id
  }

  if (slug) {
    const slugId = uniqueGatewayId(list, x => normGatewayName(x.id) === slug)

    if (slugId) {
      return slugId
    }

    const byGateway = uniqueGatewayId(list, x => normGatewayName(x.gateway) === slug)

    if (byGateway) {
      return byGateway
    }

    const byAlias = uniqueGatewayId(list, x => {
      const names = [
        x.gateway,
        x.device,
        x.hostname,
        ...(Array.isArray(x.aliases) ? x.aliases : []),
        ...hostNamesFromSshHost(x.host),
        ...hostNamesFromUrl(x.url)
      ]
        .flatMap(v => {
          const s = (v ?? '').trim()

          return s ? [normGatewayName(s.split('.')[0]), normGatewayName(s)] : []
        })
        .filter(Boolean)

      return new Set(names).has(slug)
    })

    if (byAlias) {
      return byAlias
    }
  }

  const byExactLabel = uniqueGatewayId(list, x => (x.label ?? '').trim().toLowerCase() === low)

  if (byExactLabel) {
    return byExactLabel
  }

  if (slug) {
    const bySlugLabel = uniqueGatewayId(list, x => normGatewayName(x.label) === slug)

    if (bySlugLabel) {
      return bySlugLabel
    }
  }

  if (low === 'hub' || low === 'hermes-hub') {
    return (
      list.find(x => x.id === 'hermes-hub')?.id ??
      uniqueGatewayId(list, x => x.kind !== 'local' && /\bhub\b/i.test(`${x.id} ${x.label ?? ''}`))
    )
  }

  if (low === 'local' || slug === 'this-device') {
    const loc = list.find(x => x.kind === 'local')

    return loc ? loc.id : null
  }

  return null
}
