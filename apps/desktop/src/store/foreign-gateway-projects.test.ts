import { act, renderHook, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { gatewayProjectId, mapForeignGatewayProjectNode } from '@/app/chat/sidebar/projects/gateway-project-rows'
import type { SidebarProjectTree } from '@/app/chat/sidebar/projects/workspace-groups'
import { useEnteredProjectSessions } from '@/app/chat/sidebar/use-entered-project-sessions'
import { hermesApi } from '@/hermes'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { activeGatewayConnectionId } from '@/store/gateway'
import { $activeGatewayProfile, $profiles, setShowAllProfiles } from '@/store/profile'
import { $projectScope, ALL_PROJECTS } from '@/store/project-scope'
import { applyConfiguredDefaultProjectDir } from '@/store/session'

import {
  $foreignGatewayProjectTrees,
  $startWorkSessionRequest,
  _resetForeignGatewayProjectTreesForTests,
  goToProject,
  refreshProjectTree,
  resolveNewSessionCwd
} from './projects'

vi.mock('@/i18n', () => ({ translateNow: (key: string) => key }))
vi.mock('@/store/notifications', () => ({ notify: vi.fn() }))
vi.mock('@/store/gateway', () => ({
  $gateway: atom(null),
  activeGateway: vi.fn(() => null),
  activeGatewayConnectionId: vi.fn(() => 'local'),
  ensureActiveGatewayOpen: vi.fn(),
  isActivePrimary: vi.fn(() => true)
}))
vi.mock('@/hermes', () => ({
  getHermesConfig: vi.fn(),
  getProfiles: vi.fn(),
  hermesApi: vi.fn(),
  setApiRequestProfile: vi.fn(),
  STARTUP_REQUEST_TIMEOUT_MS: 1000
}))

const hermesApiMock = vi.mocked(hermesApi)

function registryWithHub() {
  return {
    version: 2,
    primary: 'local',
    secureTokenStorage: true,
    connections: [
      { id: 'local', label: 'This device', kind: 'local', tokenSet: false, tokenPreview: null },
      { id: 'hermes-hub', label: 'hub (EC2)', kind: 'remote', tokenSet: true, tokenPreview: null }
    ]
  } as NonNullable<typeof $connectionsRegistry.value>
}

function makeHubNode(title = 'Hub chat 1', sessionCount = 2): SidebarProjectTree {
  return {
    id: '/home/ubuntu/code/pr',
    label: 'pr',
    path: '/home/ubuntu/code/pr',
    isAuto: true,
    repos: [
      {
        id: '/home/ubuntu/code/pr',
        label: 'pr',
        path: '/home/ubuntu/code/pr',
        sessionCount,
        groups: [{ id: '/home/ubuntu/code/pr::branch::main', isMain: true, label: 'main', path: '/home/ubuntu/code/pr', sessions: [] }]
      }
    ],
    sessionCount,
    previewSessions: [{ id: 'hub-s1', connection_id: 'hermes-hub', profile: 'research', cwd: '/home/ubuntu/code/pr', title } as never],
    sessionIds: ['hub-s1']
  }
}

describe('foreign gateway project tree eviction and routing invariants', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    _resetForeignGatewayProjectTreesForTests()
    $connectionsRegistry.set(registryWithHub())
    $activeGatewayProfile.set('default')
    $profiles.set([{ is_default: true, name: 'default' } as never])
    setShowAllProfiles(true)
    $projectScope.set(ALL_PROJECTS)
    $startWorkSessionRequest.set(null)
    applyConfiguredDefaultProjectDir('/Users/daveey/code/default-local')
    vi.mocked(activeGatewayConnectionId).mockReturnValue('local')
  })

  afterEach(() => {
    setShowAllProfiles(false)
    $projectScope.set(ALL_PROJECTS)
    $startWorkSessionRequest.set(null)
    applyConfiguredDefaultProjectDir(null)
    _resetForeignGatewayProjectTreesForTests()
    $connectionsRegistry.set(null)
    delete (window as { hermesDesktop?: unknown }).hermesDesktop
  })

  it('evicts cached foreign tree on 401/403 auth rejection and in-place connection update, while keeping SWR on 429/503', async () => {
    let onChangedCb: ((payload: { connectionId: string; reason: string }) => void) | undefined

    ;(window as { hermesDesktop?: unknown }).hermesDesktop = {
      connections: {
        onChanged: (cb: (payload: { connectionId: string; reason: string }) => void) => {
          onChangedCb = cb

          return () => {
            onChangedCb = undefined
          }
        }
      }
    }

    hermesApiMock.mockImplementation(async (req: { connectionId?: null | string }) => ({
      active_id: null,
      projects: req.connectionId === 'hermes-hub' ? [makeHubNode()] : [],
      scoped_session_ids: [],
      errors: []
    }))

    await refreshProjectTree()
    expect($foreignGatewayProjectTrees.get().get('hermes-hub')).toHaveLength(1)

    // 429 rate-limit is transient -> preserves cached foreign tree.
    hermesApiMock.mockImplementation(async (req: { connectionId?: null | string }) => {
      if (req.connectionId === 'hermes-hub') {
        throw new Error("Error invoking remote method 'hermes:api': Error: 429: Too Many Requests")
      }

      return { active_id: null, projects: [], scoped_session_ids: [] }
    })
    await refreshProjectTree()
    expect($foreignGatewayProjectTrees.get().get('hermes-hub')).toHaveLength(1)

    // 401 Unauthorized is permanent -> evicts cached foreign tree immediately.
    hermesApiMock.mockImplementation(async (req: { connectionId?: null | string }) => {
      if (req.connectionId === 'hermes-hub') {
        throw new Error("Error invoking remote method 'hermes:api': Error: 401: Unauthorized")
      }

      return { active_id: null, projects: [], scoped_session_ids: [] }
    })
    await refreshProjectTree()
    expect($foreignGatewayProjectTrees.get().has('hermes-hub')).toBe(false)

    // Re-seed and verify `connections.onChanged`: 'saved' keeps cache, 'updated' evicts it.
    hermesApiMock.mockImplementation(async (req: { connectionId?: null | string }) => ({
      active_id: null,
      projects: req.connectionId === 'hermes-hub' ? [makeHubNode()] : [],
      scoped_session_ids: []
    }))
    await refreshProjectTree()
    expect($foreignGatewayProjectTrees.get().get('hermes-hub')).toHaveLength(1)

    onChangedCb?.({ connectionId: 'hermes-hub', reason: 'saved' })
    expect($foreignGatewayProjectTrees.get().get('hermes-hub')).toHaveLength(1)

    onChangedCb?.({ connectionId: 'hermes-hub', reason: 'updated' })
    expect($foreignGatewayProjectTrees.get().has('hermes-hub')).toBe(false)
  })

  it('routes goToProject newSession to the foreign owner and keeps resolveNewSessionCwd scoped to window projects', () => {
    $foreignGatewayProjectTrees.set(new Map([['hermes-hub', [makeHubNode()]]]))
    const foreignId = gatewayProjectId('hermes-hub', '/home/ubuntu/code/pr')

    goToProject(foreignId, { newSession: true })

    expect($projectScope.get()).toBe(foreignId)
    expect($startWorkSessionRequest.get()).toMatchObject({
      openTab: true,
      owner: { connectionId: 'hermes-hub', profile: 'research' },
      path: '/home/ubuntu/code/pr'
    })

    // A window-gateway draft must NOT inherit `/home/ubuntu/code/pr` from the foreign project scope.
    expect(resolveNewSessionCwd()).toBe('/Users/daveey/code/default-local')
  })

  it('re-hydrates an entered foreign project when gatewayProjectTree updates on foreign refresh', async () => {
    const foreignId = gatewayProjectId('hermes-hub', '/home/ubuntu/code/pr')
    const v1 = mapForeignGatewayProjectNode('hermes-hub', makeHubNode('Initial', 5))
    const v2 = mapForeignGatewayProjectNode('hermes-hub', makeHubNode('Updated', 6))

    let hydratedCalls = 0
    hermesApiMock.mockImplementation(async () => {
      hydratedCalls += 1

      return {
        active_id: null,
        projects: [makeHubNode(`Hydrated #${hydratedCalls}`, 1)],
        scoped_session_ids: ['hub-s1']
      }
    })

    const { rerender, result } = renderHook(
      ({ tree }) => useEnteredProjectSessions(foreignId, true, tree, 'local:__all__'),
      { initialProps: { tree: [v1] } }
    )

    await waitFor(() => {
      expect(hydratedCalls).toBe(1)
      expect(result.current.project?.repos[0]?.groups[0]?.sessions[0]?.title).toBe('Hydrated #1')
    })

    act(() => rerender({ tree: [v2] }))
    await waitFor(() => {
      expect(hydratedCalls).toBe(2)
      expect(result.current.project?.repos[0]?.groups[0]?.sessions[0]?.title).toBe('Hydrated #2')
    })
  })
})
