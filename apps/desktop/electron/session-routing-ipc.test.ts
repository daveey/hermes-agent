import assert from 'node:assert/strict'

import { expect, test, vi } from 'vitest'

import { HERMES_API_EXPECTED_404 } from './api-expected-404'
import { rpcPhaseTimer } from './rpc-phases'
import { createSessionRoutingController, registerSessionRoutingIpc, type SessionRoutingIpcDeps } from './session-routing-ipc'

test('throughput diagnostics reach only the invoking renderer and never change request results', async () => {
  const handlers = new Map<string, (...args: any[]) => unknown>()
  registerSessionRoutingIpc({ handle: (channel, listener) => { handlers.set(channel, listener) } }, makeDeps({
    fetchJsonForBackend: async () => {
      const stop = rpcPhaseTimer('response_decode')
      stop()

      return { ok: true }
    }
  }))
  const api = handlers.get('hermes:api')!
  const send = vi.fn()
  await api({ sender: { send } }, { connectionId: 'hermes-hub', path: '/api/plugins/throughput/kanban?private=value' })
  expect(send).toHaveBeenCalledTimes(1)
  expect(send.mock.calls[0][0]).toBe('hermes:apiPhase')
  expect(send.mock.calls[0][1]).toBe('response_decode')
  expect(send.mock.calls[0]).toHaveLength(3)
  send.mockClear()
  await api({ sender: { send } }, { connectionId: 'hermes-hub', path: '/api/status' })
  expect(send).not.toHaveBeenCalled()

  const result = await api({ sender: { send: () => { throw Error('destroyed renderer') } } }, {
    connectionId: 'hermes-hub', path: '/api/plugins/throughput/kanban'
  })

  expect(result).toEqual({ ok: true })
})

function makeDeps(overrides: Partial<SessionRoutingIpcDeps> = {}): SessionRoutingIpcDeps {
  return {
    afterProfileRequest: vi.fn(),
    backendConnectionStatePromise: () => null,
    backendDialClaimsRun: async (_key, fn) => fn(),
    backendPoolEntries: () => [],
    configuredRemoteProfileNames: () => [],
    ensureBackend: vi.fn(async () => ({ baseUrl: 'http://127.0.0.1:8000', mode: 'local', token: 't' })),
    ensureRegistryBackend: vi.fn(async (connectionId, profile) => ({
      baseUrl: `http://${connectionId}.local`,
      connectionId,
      mode: 'remote',
      profile: profile || 'default',
      sharedRemote: true,
      token: 't'
    })),
    fetchJsonForBackend: vi.fn(async () => ({ sessions: [] })),
    flushDesktopLogBufferSync: vi.fn(),
    forgetLocalGatewayDescriptor: vi.fn(),
    forgetRegistryLocalGatewayDescriptor: vi.fn(),
    globalRemoteActive: () => false,
    globalRemoteSessions: {
      aggregateBackend: async () => null,
      fetchOptions: () => undefined,
      request: vi.fn(async () => ({ ok: true }))
    },
    isValidProfileName: name => /^[a-z0-9_-]+$/i.test(name),
    launchedProfiles: {
      answerOr: async (_req, _remote, fallback) => fallback()
    },
    prepareProfileDeleteRequest: vi.fn(async () => null),
    prepareProfileRenameRequest: vi.fn(async () => null),
    probeConnectionInstallId: vi.fn(async () => undefined),
    profileDeletionGateAcquire: () => () => undefined,
    profileHasRemoteOverride: () => false,
    profileRouteOptions: () => ({}),
    readDesktopConnectionConfig: () => ({ mode: 'local', profiles: {} }),
    readDesktopConnectionsRegistry: () => ({
      connections: [
        { id: 'local', kind: 'local', label: 'Local' },
        { id: 'hermes-hub', kind: 'remote', label: 'Hub', url: 'https://hub.example.com' }
      ],
      primary: 'local'
    }),
    rememberLog: vi.fn(),
    stopPoolBackend: vi.fn(async () => undefined),
    teardownSshScope: vi.fn(async () => undefined),
    ...overrides
  }
}

test('fetchPerProfileGatewayAggregate merges /api/profiles/projects/tree per profile on gatewayEndpoint descriptors', async () => {
  const fetchJsonForBackend = vi.fn(async (_desc, reqPath: string) => {
    if (reqPath === '/api/profiles') {
      return { profiles: [{ name: 'default' }, { name: 'work' }] }
    }

    if (reqPath === '/api/profiles/projects/tree?profile=default') {
      return {
        projects: [
          {
            id: 'p1',
            lastActive: 10,
            mergeKey: '/repo',
            path: '/repo',
            previewSessions: [{ id: 's1', last_active: 10 }],
            repos: [],
            sessionCount: 1,
            totalCostUsd: 0.5,
            totalTokens: 100
          }
        ]
      }
    }

    if (reqPath === '/api/profiles/projects/tree?profile=work') {
      return {
        projects: [
          {
            id: 'p2',
            lastActive: 20,
            mergeKey: '/repo',
            path: '/repo',
            previewSessions: [{ id: 's2', last_active: 20 }],
            repos: [],
            sessionCount: 2,
            totalCostUsd: 1.5,
            totalTokens: 200
          }
        ]
      }
    }

    throw new Error(`unexpected path: ${reqPath}`)
  })

  const controller = createSessionRoutingController(makeDeps({ fetchJsonForBackend }))

  const merged = (await controller.fetchPerProfileGatewayAggregate(
    { baseUrl: 'http://127.0.0.1:8000', gatewayEndpoint: true },
    '/api/profiles/projects/tree',
    { method: 'GET' }
  )) as any

  assert.equal(merged.projects.length, 1)
  assert.equal(merged.projects[0].sessionCount, 3)
  assert.equal(merged.projects[0].totalTokens, 300)
  assert.deepEqual(
    merged.projects[0].previewSessions.map((s: any) => s.id),
    ['s2', 's1']
  )
})

test('interceptSessionRequestForRemote returns undefined when no remote overrides or pooled registry sources exist', async () => {
  const controller = createSessionRoutingController(makeDeps())

  assert.equal(await controller.interceptSessionRequestForRemote({ method: 'GET', path: '/api/profiles/sessions?profile=all' }), undefined)
})

test('interceptSessionRequestForRemote routes global-remote session mutations with profile query and body', async () => {
  const remoteRequest = vi.fn(async () => ({ ok: true }))

  const controller = createSessionRoutingController(
    makeDeps({
      globalRemoteActive: () => true,
      globalRemoteSessions: {
        aggregateBackend: async () => null,
        fetchOptions: () => undefined,
        request: remoteRequest
      }
    })
  )

  const res = await controller.interceptSessionRequestForRemote({
    body: { title: 'Renamed' },
    method: 'PATCH',
    path: '/api/sessions/sess-1?profile=research'
  })

  assert.deepEqual(res, { ok: true })
  expect(remoteRequest).toHaveBeenCalledWith('/api/sessions/sess-1?profile=research', 'PATCH', {
    profile: 'research',
    title: 'Renamed'
  })
})

test('registerSessionRoutingIpc registers hermes:api, maps expected 404s, and dispatches registry requests', async () => {
  const handlers = new Map<string, (...args: any[]) => unknown>()

  const fetchJsonForBackend = vi.fn(async (_desc, reqPath: string) => {
    if (reqPath.includes('missing')) {
      throw new Error('404: {"detail":"not found"}')
    }

    return { sessions: [{ id: 's-hub' }] }
  })

  registerSessionRoutingIpc(
    {
      handle: (channel, listener) => {
        handlers.set(channel, listener)
      }
    },
    makeDeps({ fetchJsonForBackend })
  )

  const api = handlers.get('hermes:api')!
  const okRes = (await api({}, { connectionId: 'hermes-hub', method: 'GET', path: '/api/sessions', profile: 'work' })) as any
  assert.equal(okRes.sessions[0].connection_id, 'hermes-hub')

  const notFoundRes = (await api({}, { connectionId: 'hermes-hub', method: 'GET', path: '/api/sessions/missing' })) as any
  assert.match(notFoundRes[HERMES_API_EXPECTED_404], /404:/)
})
