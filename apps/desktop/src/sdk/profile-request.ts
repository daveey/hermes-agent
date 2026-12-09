import { shellCopy } from '@/lib/shell-copy'
import { requestGatewayForAgent, requestGatewayForProfile, type SpawnPriority } from '@/store/gateway'
import { $profiles } from '@/store/profile'

import { type PluginGatewayRequestOptions, requestWithGatewayReconnect } from './gateway-reconnect'

/** Plugin-facing profile routing for `host.requestProfile` and friends. */

export interface PluginProfileRoute {
  connectionId: string
  mode: 'local' | 'remote'
  /** Electron's authoritative registry primary. Absent on older shells. */
  primary?: true
  /** Desktop profile used to select the connection route. */
  profile: string
  /** Backend Hermes profile served by that route. */
  targetProfile: string
}

/** Options a plugin may attach to one `host.requestProfile` call. */
export interface PluginProfileRequestOptions extends PluginGatewayRequestOptions {
  /** Tag the dial that may cold-spawn this route's backend. Default
   *  'background'; an explicit user action passes 'foreground' so its spawn
   *  takes the pool's reserved interactive slot (#102281 primitive). */
  spawnPriority?: SpawnPriority
}

export async function requestPluginProfile<T>(
  route: PluginProfileRoute | string,
  method: string,
  params: Record<string, unknown>,
  timeoutMs?: number,
  options?: PluginProfileRequestOptions
): Promise<T> {
  // Snapshot the caller's descriptor so mutation during a reconnect cannot redirect a replay.
  const target = typeof route === 'string' ? route : { ...route }

  const owner = typeof target === 'string' ? target.trim() || 'default' : target.targetProfile

  if (options?.waitForReconnect && params.profile !== undefined && params.profile !== owner) {
    throw new Error('Reconnect request profile must match its route targetProfile')
  }

  const payload = options?.waitForReconnect ? { ...params, profile: owner } : params

  let attempted = false

  return requestWithGatewayReconnect(method, payload, timeoutMs, options, async (body, timeout, signal) => {
    if (attempted && typeof target !== 'string' && !(await pluginRouteStillRegistered(target))) {
      throw new Error(pluginRouteGoneMessage(target.profile))
    }

    signal?.throwIfAborted()
    attempted = true

    return requestPluginProfileOnce<T>(target, method, body, timeout, options?.spawnPriority, signal)
  })
}

async function requestPluginProfileOnce<T>(
  route: PluginProfileRoute | string,
  method: string,
  params: Record<string, unknown>,
  timeoutMs?: number,
  spawnPriority?: SpawnPriority,
  signal?: AbortSignal
): Promise<T> {
  signal?.throwIfAborted()

  // Preserve the exact call arity the pool tests pin: pass the deadline and the
  // dial options only when the caller set them, so a plain routed RPC keeps its
  // four-argument shape and a timeout-only caller its five-argument shape.
  const dialProfile = (profile: string): Promise<T> =>
    signal || spawnPriority
      ? requestGatewayForProfile<T>(profile, method, params, timeoutMs, signal, { spawnPriority })
      : timeoutMs === undefined
        ? requestGatewayForProfile<T>(profile, method, params)
        : requestGatewayForProfile<T>(profile, method, params, timeoutMs)

  if (typeof route !== 'string') {
    if (!route.connectionId.trim() || !route.profile.trim() || !route.targetProfile.trim()) {
      throw new Error('Profile route must include connectionId, profile, and targetProfile')
    }

    if (signal || spawnPriority) {
      return requestGatewayForAgent<T>(route.connectionId, route.profile, method, params, timeoutMs, signal, {
        spawnPriority
      })
    }

    return timeoutMs === undefined
      ? requestGatewayForAgent<T>(route.connectionId, route.profile, method, params)
      : requestGatewayForAgent<T>(route.connectionId, route.profile, method, params, timeoutMs)
  }

  const getAgentRoster = window.hermesDesktop?.getAgentRoster

  if (!getAgentRoster) {
    return dialProfile(route)
  }

  const roster = await getAgentRoster()
  signal?.throwIfAborted()
  const profile = route.trim() || 'default'
  const soleLocalSource = roster.sources.length === 1 && roster.sources[0]?.kind === 'local'

  // The string overload is compatibility-only. A sole local registry is the
  // one topology where a profile name is intrinsically unambiguous, even when
  // its live enumeration transiently failed. Any additional source requires a
  // descriptor because an undialed/unreachable source may expose the same name.
  if (soleLocalSource) {
    return dialProfile(profile)
  }

  throw new Error(
    `Profile "${profile}" requires a route descriptor from host.profileRoutes(); profile-only routing is limited to legacy/local profiles.`
  )
}

/** Why a retry stopped: the route `pluginRouteStillRegistered` re-read is gone. */
export const pluginRouteGoneMessage = (profile: string) =>
  shellCopy({
    classic: `The ${profile} gateway is no longer available.`,
    redesign: `The machine running ${profile} is no longer available.`
  })

/** Re-read Electron's current registry before retrying an exact-owner wake.
 *  A route that was removed or replaced while the first hydration wait ran is
 *  no longer authority to touch that backend, even when its labels still look
 *  identical. */
export async function pluginRouteStillRegistered(route: PluginProfileRoute): Promise<boolean> {
  const getProfileRoutes = window.hermesDesktop?.getProfileRoutes

  if (!getProfileRoutes) {
    return false
  }

  try {
    const routes = await getProfileRoutes($profiles.get().map(profile => profile.name))

    return routes.some(
      candidate =>
        candidate.connectionId === route.connectionId &&
        candidate.profile === route.profile &&
        candidate.targetProfile === route.targetProfile
    )
  } catch {
    return false
  }
}
