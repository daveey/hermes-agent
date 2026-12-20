import { HERMES_API_EXPECTED_404 } from './api-expected-404'
import type { BackendFetchOptions } from './api-transport'
import {
  apiRequestRegistryConnectionId,
  pathForRegistryBackendRequest,
  profileSshOverride,
  resolveProfileApiRequest
} from './connection-config'
import {
  backendScopeKey,
  backendScopePrefix,
  type RegistryConnection,
  registrySourceOwnsPrimaryBackend
} from './connection-registry'
import { DEFAULT_FETCH_TIMEOUT_MS, resolveTimeoutMs } from './hardening'
import { redialLocalGateway } from './local-gateway'
import {
  dispatchConnectionScopedProfileDelete,
  profileNameFromDeleteRequest,
  resolveRouteProfile
} from './profile-delete-routing'
import { profileRenameFromRequest } from './profile-rename-routing'
import {
  applyRemoteProfileSessionOutcomes,
  assembleSidebarSessionSlices,
  buildSidebarSessionSliceParams,
  composeUnifiedSessionResponse,
  fetchAllProfilesAggregatePerProfile,
  fetchAllProfilesSessionsPerProfile,
  fetchPrimaryProfileSessions,
  fetchRemoteProfileSessions,
  findRemoteOwnerProfileForSession,
  hasPinnedRegistrySessionSource,
  isAllProfilesAggregateRequest,
  isAllProfilesSessionListRequest,
  isNotFoundApiError,
  isRemoteSessionRequestPath,
  mergeRegistrySessionRows,
  type RegistrySessionSource,
  remoteOwnerRoutePath,
  remoteProfileQueryScope,
  settleRemoteProfileSessions,
  shouldIncludeLocalRegistrySessionSource,
  tagPrimaryAggregateRows,
  tagRegistrySessionResponse,
  tagRemoteSessionRows
} from './profile-session-routing'
import { sendRegistryApiRequest } from './registry-api-redial'
import {
  boundedInstallId,
  createPrimaryInstallIdResolver,
  INSTALL_ID_NEGATIVE_TTL_MS,
  INSTALL_ID_TTL_MS
} from './registry-backend-identity'
import { fetchSidebarSessionSlicesWithExclusions } from './registry-session-filter'
import { collectRegistrySessionSources } from './registry-session-sources'
import { createRemoteOwnerCache } from './remote-owner-cache'
/**
 * Session and profile-aggregate routing + `hermes:api` IPC orchestration.
 *
 * Extracted from `main.ts` so remote-profile session interception, registry
 * source assembly, per-profile gateway aggregation (`/api/profiles/sessions*`,
 * `/api/profiles/projects/tree`), and `hermes:api` dispatch are testable in
 * isolation without Electron runtime coupling.
 */
import { withRpcPhases } from './rpc-phases'
import { sharedSshProfiles } from './ssh-shared-profile-backend'
import type { SshTeardownReason } from './ssh-teardown-policy'

export interface SessionRoutingIpcHandleTarget {
  handle: (channel: string, listener: (event: unknown, ...args: any[]) => unknown) => void
}

export interface SessionRoutingIpcDeps {
  afterProfileRequest: (
    connectionId: null | string,
    request: any,
    response: unknown,
    backendMode: string
  ) => void
  backendConnectionStatePromise: () => Promise<any> | null
  backendDialClaimsRun: <T>(key: string, fn: () => Promise<T>) => Promise<T>
  backendPoolEntries: () => Iterable<[string, any]>
  configuredRemoteProfileNames: () => string[]
  ensureBackend: (profile: any, opts?: any) => Promise<any>
  ensureRegistryBackend: (
    connectionId: string,
    profile: any,
    correlationId?: string,
    opts?: any
  ) => Promise<any>
  fetchJsonForBackend: (descriptor: any, path: string, opts?: BackendFetchOptions) => Promise<any>
  flushDesktopLogBufferSync: () => void
  forgetLocalGatewayDescriptor: (profile: any, request: any, failed: any) => void
  forgetRegistryLocalGatewayDescriptor: (connectionId: string, profile: any, failed: any) => void
  globalRemoteActive: () => boolean
  globalRemoteSessions: {
    aggregateBackend: () => Promise<any>
    fetchOptions: () => any
    request: (path: string, method: string, body?: unknown) => Promise<any>
  }
  isValidProfileName: (profile: string) => boolean
  launchedProfiles: {
    answerOr: (
      request: any,
      remote: { dial: () => Promise<any>; kind: () => any } | undefined,
      fallback: () => Promise<any>
    ) => Promise<any>
  }
  prepareProfileDeleteRequest: (request: any) => Promise<any>
  prepareProfileRenameRequest: (request: any) => Promise<{
    complete: () => Promise<void>
    rollback: () => Promise<void>
    routeProfile: string
  } | null>
  probeConnectionInstallId: (connectionId: string, descriptor: any) => Promise<string | undefined>
  profileDeletionGateAcquire: (profile: string) => () => void
  profileHasRemoteOverride: (profile: string) => boolean
  profileRouteOptions: (profile: any, request: any) => any
  readDesktopConnectionConfig: () => any
  readDesktopConnectionsRegistry: () => { connections: RegistryConnection[]; primary?: null | string }
  rememberLog: (line: string) => void
  stopPoolBackend: (key: string) => Promise<void> | void
  teardownSshScope: (key: string, reason: SshTeardownReason) => Promise<void>
}

export interface SessionRoutingController {
  dispatchRegistryApiRequest: (
    request: any,
    registryConnectionId: string,
    routeProfile?: any,
    requestProfile?: any
  ) => Promise<any>
  fetchPerProfileGatewayAggregate: (
    descriptor: any,
    path: string,
    opts?: BackendFetchOptions
  ) => Promise<unknown | undefined>
  handleHermesApiRequest: (request: any) => Promise<any>
  interceptSessionRequestForRemote: (request: any, registryConnectionId?: null | string) => Promise<unknown>
  registryConnectionKind: (connectionId: string) => RegistryConnection['kind']
}

const rowsOf = (data: any) => (Array.isArray(data?.sessions) ? data.sessions : [])

function formatApiRequestFailure(
  request: { method?: string; path?: string } | null | undefined,
  error: unknown
): string {
  const method = String(request?.method ?? 'GET').toUpperCase()
  const path = String(request?.path ?? '(no path)').slice(0, 500)
  const detail = error instanceof Error ? (error.stack ?? error.message) : String(error)

  return `[hermes:api ${method} ${path}] ${detail}`.slice(0, 6000)
}

function cloneRequestBodyWithScope(body: unknown, scopeKey: 'profile', scopeValue: string): unknown {
  if (!body || typeof body !== 'object') {
    return body
  }

  return { ...(body as Record<string, unknown>), [scopeKey]: scopeValue }
}

/** Build the session/aggregate routing controller backed by main's injected transport & registry state. */
export function createSessionRoutingController(deps: SessionRoutingIpcDeps): SessionRoutingController {
  const remoteOwnerCache = createRemoteOwnerCache()

  const requestJsonForProfile = async (profile: string | null, path: string, method: string, body?: unknown) => {
    const conn = await deps.ensureBackend(profile)

    return deps.fetchJsonForBackend(conn, path, { method, body: body as any, timeoutMs: DEFAULT_FETCH_TIMEOUT_MS })
  }

  const fetchJsonForProfile = (profile: string | null, path: string) => requestJsonForProfile(profile, path, 'GET')

  const primaryBackendInstallId = createPrimaryInstallIdResolver({
    resolve: () => deps.globalRemoteSessions.aggregateBackend(),
    status: descriptor => deps.fetchJsonForBackend(descriptor, '/api/status', { timeoutMs: 2_000 }),
    ttlMs: INSTALL_ID_TTL_MS,
    negativeTtlMs: INSTALL_ID_NEGATIVE_TTL_MS
  })

  const remoteSessionList = async (profile: string, searchParams: URLSearchParams) => {
    const sshOverride = profileSshOverride(deps.readDesktopConnectionConfig(), profile)

    const data = await fetchRemoteProfileSessions(profile, searchParams, fetchJsonForProfile, {
      remoteProfileAlias: sshOverride?.remoteProfile
    })

    const rows = tagRemoteSessionRows(
      rowsOf(data),
      remoteProfileQueryScope(profile, sshOverride?.remoteProfile) || profile
    )

    return { ...(data as any), sessions: rows }
  }

  const remoteOwnerProfileForSession = async (sessionId: string): Promise<string | null> => {
    if (!sessionId) {
      return null
    }

    const remoteProfiles = deps.configuredRemoteProfileNames()

    if (remoteProfiles.length === 0) {
      return null
    }

    const cached = remoteOwnerCache.fresh(sessionId)

    if (cached) {
      return cached.profile
    }

    const owner = await findRemoteOwnerProfileForSession(sessionId, remoteProfiles, (profile, params) =>
      remoteSessionList(profile, params)
    ).catch(() => null)

    remoteOwnerCache.remember(sessionId, owner)

    return owner
  }

  const reusedPrimarySshDescriptor = async (
    registry: { connections: RegistryConnection[]; primary?: null | string },
    connectionId: string
  ) => {
    const pending = connectionId === registry.primary ? deps.backendConnectionStatePromise() : null

    if (!pending) {
      return null
    }

    try {
      const descriptor = await Promise.race([
        pending,
        new Promise<never>((_resolve, reject) => setTimeout(() => reject(new Error('pending')), 2_000))
      ])

      return descriptor?.mode === 'remote' &&
        descriptor.remoteKind === 'ssh' &&
        registrySourceOwnsPrimaryBackend(registry as any, connectionId, descriptor)
        ? descriptor
        : null
    } catch {
      return null
    }
  }

  const pooledRegistrySessionSources = async (includeLocal = false): Promise<RegistrySessionSource[]> => {
    const registry = deps.readDesktopConnectionsRegistry()

    return collectRegistrySessionSources(
      {
        connections: registry.connections,
        pool: deps.backendPoolEntries(),
        scopePrefix: backendScopePrefix,
        reusedPrimary: connectionId => reusedPrimarySshDescriptor(registry, connectionId),
        installId: (connectionId, descriptor) => boundedInstallId(deps.probeConnectionInstallId(connectionId, descriptor)),
        sharedProfiles: sharedSshProfiles
      },
      includeLocal
    )
  }

  const mergeRemoteProfileSessions = async (
    searchParams: URLSearchParams,
    remoteProfiles: string[],
    registrySourcesOverride: RegistrySessionSource[] | null = null,
    pinned: null | string = null
  ) => {
    const limit = Math.max(1, Number(searchParams.get('limit')) || 20)
    const offset = Math.max(0, Number(searchParams.get('offset')) || 0)
    const order = searchParams.get('order') === 'created' ? 'started_at' : 'last_active'

    const base = (await fetchPrimaryProfileSessions(searchParams, fetchJsonForProfile, {
      prefixForMerge: true,
      aggregate: deps.globalRemoteSessions.fetchOptions()
    })) as any

    if (pinned) {
      await tagPrimaryAggregateRows(base, deps.globalRemoteSessions.aggregateBackend, pinned)
    }

    const remoteParams = new URLSearchParams(searchParams)
    remoteParams.set('limit', String(limit + offset))
    remoteParams.set('offset', '0')

    const remoteSet = new Set(remoteProfiles)
    const merged = rowsOf(base).filter((s: any) => !remoteSet.has(s?.profile))
    const profileTotals = { ...(base.profile_totals || {}) }
    let total = (Number(base.total) || 0) - remoteProfiles.reduce((n, p) => n + (profileTotals[p] || 0), 0)

    const remoteOutcomes = await settleRemoteProfileSessions(remoteProfiles, name =>
      remoteSessionList(name, remoteParams)
    )

    const { total: remoteTotal, errors: remoteErrors } = applyRemoteProfileSessionOutcomes(
      remoteOutcomes,
      merged,
      profileTotals,
      total
    )

    total = remoteTotal

    const registrySources = registrySourcesOverride || (await pooledRegistrySessionSources())

    if (registrySources.length) {
      const getRegistryJson = (descriptor: any, path: string) =>
        deps.fetchJsonForBackend(descriptor, path, { timeoutMs: 10_000 })

      const identity = {
        primaryBackendId: await primaryBackendInstallId(),
        unknownPrimaryProfiles: remoteProfiles
      }

      total += await mergeRegistrySessionRows(
        registrySources,
        remoteParams,
        getRegistryJson,
        merged,
        profileTotals,
        identity
      )
    }

    const recency = (s: any) => s?.[order] ?? s?.started_at ?? 0
    merged.sort((a: any, b: any) => recency(b) - recency(a))

    const archivedOnly = searchParams.get('archived') === 'only'

    return composeUnifiedSessionResponse(base, merged, offset, limit, total, profileTotals, remoteErrors, {
      archivedOnly
    })
  }

  const fetchProfilesSessionSlice = async (
    searchParams: URLSearchParams,
    remoteProfiles: string[],
    registrySources: RegistrySessionSource[] | null = null,
    pinnedConnectionId: null | string = null
  ) => {
    const requested = (searchParams.get('profile') || 'all').trim() || 'all'

    if (requested !== 'all') {
      if (deps.profileHasRemoteOverride(requested)) {
        return remoteSessionList(requested, searchParams)
      }

      return fetchPrimaryProfileSessions(searchParams, fetchJsonForProfile, {
        aggregate: deps.globalRemoteSessions.fetchOptions()
      })
    }

    return mergeRemoteProfileSessions(searchParams, remoteProfiles, registrySources, pinnedConnectionId)
  }

  const interceptSessionListRequest = async (
    request: any,
    pathname: string,
    searchParams: URLSearchParams,
    registryConnectionId: null | string
  ) => {
    const remoteProfiles = deps.configuredRemoteProfileNames()

    const pooledSources = await pooledRegistrySessionSources(
      shouldIncludeLocalRegistrySessionSource(registryConnectionId, !deps.globalRemoteActive())
    )

    if (
      !hasPinnedRegistrySessionSource(
        registryConnectionId,
        request?.profile,
        pooledSources,
        !deps.globalRemoteActive()
      )
    ) {
      return undefined
    }

    if (remoteProfiles.length === 0 && pooledSources.length === 0) {
      return undefined
    }

    if (pathname === '/api/profiles/sessions/sidebar') {
      const slices = buildSidebarSessionSliceParams(searchParams)

      const [recents, cron, messaging] = await fetchSidebarSessionSlicesWithExclusions(
        pooledSources,
        searchParams,
        slices,
        (sliceParams, sources) => fetchProfilesSessionSlice(sliceParams, remoteProfiles, sources, registryConnectionId)
      )

      return assembleSidebarSessionSlices(recents, cron, messaging)
    }

    const requested = (searchParams.get('profile') || 'all').trim() || 'all'

    if (requested !== 'all') {
      return deps.profileHasRemoteOverride(requested) ? remoteSessionList(requested, searchParams) : undefined
    }

    return mergeRemoteProfileSessions(searchParams, remoteProfiles, pooledSources, registryConnectionId)
  }

  const interceptRemoteSessionItemRequest = async (
    request: any,
    method: string,
    pathname: string,
    searchParams: URLSearchParams
  ) => {
    let profile = (searchParams.get('profile') || request.profile || '').trim()

    if (!profile) {
      const sessionId = decodeURIComponent(pathname.split('/')[3] || '')
      profile = (await remoteOwnerProfileForSession(sessionId)) || ''

      if (!profile) {
        return undefined
      }
    }

    if (deps.profileHasRemoteOverride(profile)) {
      const ownerScope =
        remoteProfileQueryScope(profile, profileSshOverride(deps.readDesktopConnectionConfig(), profile)?.remoteProfile) ||
        profile

      const ownerPath = remoteOwnerRoutePath(pathname, searchParams, ownerScope)

      if (method === 'GET') {
        return fetchJsonForProfile(profile, ownerPath)
      }

      const body = ownerScope ? cloneRequestBodyWithScope(request.body, 'profile', ownerScope) : request.body

      return requestJsonForProfile(profile, ownerPath, method, body)
    }

    if (deps.globalRemoteActive()) {
      const passthroughParams = new URLSearchParams(searchParams)
      passthroughParams.set('profile', profile)
      const path = `${pathname}?${passthroughParams.toString()}`

      if (method === 'GET') {
        return deps.globalRemoteSessions.request(path, method)
      }

      const body =
        request.body && typeof request.body === 'object' ? { ...request.body, profile } : { profile }

      return deps.globalRemoteSessions.request(path, method, body)
    }

    return undefined
  }

  const interceptSessionRequestForRemote = async (request: any, registryConnectionId: null | string = null) => {
    if (typeof request?.path !== 'string') {
      return undefined
    }

    const method = (request.method || 'GET').toUpperCase()
    let parsed: URL

    try {
      parsed = new URL(request.path, 'http://x')
    } catch {
      return undefined
    }

    const { pathname, searchParams } = parsed

    if (method === 'GET' && (pathname === '/api/profiles/sessions' || pathname === '/api/profiles/sessions/sidebar')) {
      return interceptSessionListRequest(request, pathname, searchParams, registryConnectionId)
    }

    if (isRemoteSessionRequestPath(pathname)) {
      return interceptRemoteSessionItemRequest(request, method, pathname, searchParams)
    }

    return undefined
  }

  const registryConnectionKind = (connectionId: string) => {
    const registry = deps.readDesktopConnectionsRegistry()
    const source = registry.connections.find(connection => connection.id === connectionId)

    if (!source) {
      throw new Error(`No connection with id "${connectionId}".`)
    }

    return source.kind
  }

  const dispatchRegistryApiRequest = async (
    request: any,
    registryConnectionId: string,
    routeProfile = request?.profile,
    requestProfile = request?.profile
  ) => {
    const { connection, requestPath, response } = await sendRegistryApiRequest<any, any>({
      ensure: () =>
        request?.passive
          ? deps.ensureRegistryBackend(registryConnectionId, routeProfile, '', { passive: true })
          : deps.backendDialClaimsRun(backendScopeKey(registryConnectionId, routeProfile), () =>
              deps.ensureRegistryBackend(registryConnectionId, routeProfile)
            ),
      fetch: (current, currentPath) =>
        deps.fetchJsonForBackend(current, currentPath, {
          method: request?.method,
          body: request?.body,
          upload: request?.upload,
          timeoutMs: resolveTimeoutMs(request?.timeoutMs, DEFAULT_FETCH_TIMEOUT_MS)
        }),
      forget: failed => deps.forgetRegistryLocalGatewayDescriptor(registryConnectionId, routeProfile, failed),
      pathFor: current =>
        pathForRegistryBackendRequest(request.path, requestProfile, current, request?.method || 'GET')
    })

    deps.afterProfileRequest(registryConnectionId, request, response, connection.mode)

    return (request?.method || 'GET').toUpperCase() === 'GET'
      ? tagRegistrySessionResponse(requestPath, response, registryConnectionId)
      : response
  }

  const forwardHermesApiRequest = async (request: any, registryConnectionId: null | string) => {
    if (registryConnectionId) {
      if (isAllProfilesSessionListRequest(request?.method, request?.path)) {
        const aggregate = await interceptSessionRequestForRemote(request, registryConnectionId)

        if (aggregate !== undefined) {
          return aggregate
        }
      }

      return dispatchRegistryApiRequest(request, registryConnectionId)
    }

    const rerouted = await interceptSessionRequestForRemote(request)

    if (rerouted !== undefined) {
      return rerouted
    }

    const profileRename = await deps.prepareProfileRenameRequest(request)
    const tornDownProfile = await deps.prepareProfileDeleteRequest(request)
    const profile = request?.profile
    const apiRoute = resolveProfileApiRequest(profile, request.path, deps.profileRouteOptions(profile, request))

    const routeProfile = profileRename
      ? profileRename.routeProfile
      : resolveRouteProfile(tornDownProfile, apiRoute.backendProfile)

    let response: unknown
    let connection: any

    try {
      const ensureOpts = {
        passive: request?.passive,
        request: { method: request?.method, path: request?.path }
      }

      connection = await deps.ensureBackend(routeProfile, ensureOpts)
      const timeoutMs = resolveTimeoutMs(request?.timeoutMs, DEFAULT_FETCH_TIMEOUT_MS)

      const send = (current: any) =>
        deps.fetchJsonForBackend(current, apiRoute.requestPath, {
          method: request?.method,
          body: request?.body,
          upload: request?.upload,
          timeoutMs
        })

      response = connection.gatewayEndpoint
        ? await redialLocalGateway({
            ensure: () => deps.ensureBackend(routeProfile, ensureOpts),
            forget: failed => deps.forgetLocalGatewayDescriptor(routeProfile, ensureOpts.request, failed),
            use: send
          })
        : await send(connection)
    } catch (error) {
      if (profileRename) {
        try {
          await profileRename.rollback()
        } catch (rollbackError) {
          deps.rememberLog(`Failed to restore primary profile after rename error: ${String(rollbackError)}`)
        }
      }

      throw error
    }

    try {
      deps.afterProfileRequest(null, request, response, connection.mode)
    } finally {
      await profileRename?.complete()
    }

    return response
  }

  const handleHermesApiRequest = async (request: any) => {
    const registryConnectionId = apiRequestRegistryConnectionId(request)

    return deps.launchedProfiles.answerOr(
      request,
      registryConnectionId
        ? {
            dial: () => deps.ensureRegistryBackend(registryConnectionId, null),
            kind: () => registryConnectionKind(registryConnectionId)
          }
        : undefined,
      () => forwardHermesApiRequest(request, registryConnectionId)
    )
  }

  const fetchPerProfileGatewayAggregate = async (
    descriptor: any,
    path: string,
    opts: BackendFetchOptions = {}
  ): Promise<unknown | undefined> => {
    if (!descriptor?.gatewayEndpoint || opts.profileScoped) {
      return undefined
    }

    const sessions = isAllProfilesSessionListRequest(opts.method, path)

    if (!sessions && !isAllProfilesAggregateRequest(opts.method, path)) {
      return undefined
    }

    const listing = (await deps.fetchJsonForBackend(descriptor, '/api/profiles', {
      timeoutMs: opts.timeoutMs
    })) as any

    const profiles = (Array.isArray(listing?.profiles) ? listing.profiles : [])
      .map((profile: any) => profile?.name)
      .filter((name: unknown): name is string => typeof name === 'string' && Boolean(name))

    const readProfile = (_profile: string, scoped: string) =>
      deps.fetchJsonForBackend(descriptor, scoped, {
        method: opts.method,
        body: opts.body,
        timeoutMs: opts.timeoutMs,
        profileScoped: true
      })

    return sessions
      ? fetchAllProfilesSessionsPerProfile(path, profiles, readProfile)
      : fetchAllProfilesAggregatePerProfile(path, profiles, readProfile)
  }

  return {
    dispatchRegistryApiRequest,
    fetchPerProfileGatewayAggregate,
    handleHermesApiRequest,
    interceptSessionRequestForRemote,
    registryConnectionKind
  }
}

/** Register `hermes:api` IPC and return the session routing controller for internal callers. */
export function registerSessionRoutingIpc(
  ipc: SessionRoutingIpcHandleTarget,
  deps: SessionRoutingIpcDeps
): SessionRoutingController {
  const controller = createSessionRoutingController(deps)

  const teardownConnectionScopedProfileBackend = async (connectionId: string, profile: string) => {
    const key = backendScopeKey(connectionId, profile)

    await Promise.all([deps.stopPoolBackend(key), deps.teardownSshScope(key, 'profile-teardown')])
  }

  ipc.handle('hermes:api', (_event, request) => withRpcPhases((phase, seconds) => {
    // Fixed route and phase domains only; no payloads or connection identifiers.
    if (String(request?.path || '').split('?')[0].startsWith('/api/plugins/throughput/')) {
      (_event as { sender?: { send: (channel: string, phase: string, seconds: number) => void } }).sender?.send('hermes:apiPhase', phase, seconds)
    }
  }, async () => {
    const deletingProfile = profileNameFromDeleteRequest(request)
    const mutatingProfile = deletingProfile || profileRenameFromRequest(request)?.oldName || null
    const registryConnectionId = apiRequestRegistryConnectionId(request)

    try {
      if (deletingProfile && registryConnectionId) {
        return await dispatchConnectionScopedProfileDelete(request, {
          acquire: profile => deps.profileDeletionGateAcquire(profile),
          connectionKind: connectionId => controller.registryConnectionKind(connectionId),
          dispatch: routeProfile =>
            controller.dispatchRegistryApiRequest(request, registryConnectionId, routeProfile, deletingProfile),
          isDefaultProfile: profile => profile === 'default',
          isValidProfileName: deps.isValidProfileName,
          prepareLocal: localRequest => deps.prepareProfileDeleteRequest(localRequest).then(() => undefined),
          teardownConnection: (connectionId, profile) => teardownConnectionScopedProfileBackend(connectionId, profile)
        })
      }

      if (!mutatingProfile) {
        return await controller.handleHermesApiRequest(request)
      }

      const releaseProfileDeletion = deps.profileDeletionGateAcquire(mutatingProfile)

      return await controller.handleHermesApiRequest(request).finally(releaseProfileDeletion)
    } catch (error) {
      if (isNotFoundApiError(error)) {
        return { [HERMES_API_EXPECTED_404]: String((error as any)?.message ?? error) }
      }

      deps.rememberLog(formatApiRequestFailure(request, error))
      deps.flushDesktopLogBufferSync()

      throw error
    }
  }))

  return controller
}
