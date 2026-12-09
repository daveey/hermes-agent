import { atom } from 'nanostores'

export interface PluginHostedSession {
  profile?: null | string
  runtimeId?: null | string
  storedSessionId?: null | string
}

export interface PluginHostedSessionEntry {
  id: symbol
  profile: null | string
  runtimeId: null | string
  storedSessionId: null | string
}

function normalizeId(value: null | string | undefined): null | string {
  const trimmed = typeof value === 'string' ? value.trim() : ''

  return trimmed || null
}

/** Visible chat sessions hosted inside plugin UI surfaces (e.g. an inline
 *  discussion drawer). Registered while mounted so preview routing, server
 *  requests, and the preview drawer treat them as on-screen sessions. */
export const $pluginHostedSessions = atom<readonly PluginHostedSessionEntry[]>([])

export function registerPluginHostedSession(session: PluginHostedSession): () => void {
  const runtimeId = normalizeId(session.runtimeId)
  const storedSessionId = normalizeId(session.storedSessionId)

  if (!runtimeId && !storedSessionId) {
    return () => undefined
  }

  const profile = normalizeId(session.profile)
  const id = Symbol('plugin-hosted-session')
  const entry: PluginHostedSessionEntry = { id, profile, runtimeId, storedSessionId }

  $pluginHostedSessions.set([...$pluginHostedSessions.get(), entry])

  let disposed = false

  return () => {
    if (disposed) {
      return
    }

    disposed = true
    const current = $pluginHostedSessions.get()
    const next = current.filter(item => item.id !== id)

    if (next.length !== current.length) {
      $pluginHostedSessions.set(next)
    }
  }
}

export function clearPluginHostedSessions(): void {
  if ($pluginHostedSessions.get().length > 0) {
    $pluginHostedSessions.set([])
  }
}

export function isPluginHostedSession(sessionId: null | string | undefined): boolean {
  const id = normalizeId(sessionId)

  if (!id) {
    return false
  }

  return $pluginHostedSessions.get().some(entry => entry.runtimeId === id || entry.storedSessionId === id)
}

export function hostedSessionStoredId(sessionId: null | string | undefined): string | undefined {
  const id = normalizeId(sessionId)

  if (!id) {
    return undefined
  }

  for (const entry of $pluginHostedSessions.get()) {
    if ((entry.runtimeId === id || entry.storedSessionId === id) && entry.storedSessionId) {
      return entry.storedSessionId
    }
  }

  return undefined
}

export function hostedSessionProfile(sessionId: null | string | undefined): string | undefined {
  const id = normalizeId(sessionId)

  if (!id) {
    return undefined
  }

  for (const entry of $pluginHostedSessions.get()) {
    if ((entry.runtimeId === id || entry.storedSessionId === id) && entry.profile) {
      return entry.profile
    }
  }

  return undefined
}

export function hostedSessionIdentitySets(entries: readonly PluginHostedSessionEntry[]): {
  runtimeIds: ReadonlySet<string>
  storedIds: ReadonlySet<string>
} {
  const runtimeIds = new Set<string>()
  const storedIds = new Set<string>()

  for (const entry of entries) {
    if (entry.runtimeId) {
      runtimeIds.add(entry.runtimeId)
    }

    if (entry.storedSessionId) {
      storedIds.add(entry.storedSessionId)
    }
  }

  return { runtimeIds, storedIds }
}
