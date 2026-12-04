import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { HermesGateway } from '@/hermes'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { setPrimaryGateway, setPrimaryGatewayConnectionId } from '@/store/gateway'
import { $gatewayProjectLooks } from '@/store/gateway-project-looks'
import { setShowAllProfiles } from '@/store/profile'
import { $foreignGatewayProjectTrees, _resetForeignGatewayProjectTreesForTests } from '@/store/projects'
import { makeSessionInfo } from '@/test/session-info'

import { enteredProjectLiveRows } from './gateway-project-rows'
import { useGatewayProjectTree } from './use-gateway-project-tree'
import type { SidebarProjectTree } from './workspace-groups'

// The window is on This device; Studio is another registered gateway with a chat in /code/app.
const studioChat = makeSessionInfo({
  id: 'studio-chat',
  connection_id: 'studio',
  profile: 'research',
  cwd: '/code/app',
  git_repo_root: '/code/app'
})

const getConnectionFor = vi.fn(() => new Promise(() => {}))

beforeEach(() => {
  $gatewayProjectLooks.set({})
  $connectionsRegistry.set({
    version: 2,
    primary: 'local',
    secureTokenStorage: true,
    connections: [
      { id: 'local', label: 'This computer', kind: 'local', tokenSet: false, tokenPreview: null },
      { id: 'studio', label: 'Studio', kind: 'remote', tokenSet: true, tokenPreview: null }
    ]
  } as NonNullable<typeof $connectionsRegistry.value>)
  ;(window as { hermesDesktop?: unknown }).hermesDesktop = { getConnectionFor }
})

afterEach(() => {
  vi.clearAllMocks()
  setPrimaryGateway(null)
  setShowAllProfiles(false)
  _resetForeignGatewayProjectTreesForTests()
  $connectionsRegistry.set(null)
  delete (window as { hermesDesktop?: unknown }).hermesDesktop
})

const settle = () => new Promise(resolve => setTimeout(resolve, 0))

describe("another gateway's project colours", () => {
  it('never dial an owner the window has no open socket to', async () => {
    const { result } = renderHook(() => useGatewayProjectTree([], [studioChat]))

    await settle()

    expect(result.current.tree.map(node => node.connectionId)).toEqual(['studio'])
    expect(getConnectionFor).not.toHaveBeenCalled()
  })

  it('are read over a socket already open to the owner', async () => {
    const request = vi.fn(async () => ({
      projects: [{ archived: false, color: '#f43f5e', folders: [], icon: null, id: 'p_app', primary_path: '/code/app' }]
    }))

    const socket = { connectionState: 'open', onState: () => () => {}, request }

    setPrimaryGateway(socket as unknown as HermesGateway, 'research')
    setPrimaryGatewayConnectionId('studio', 'remote')

    const { result } = renderHook(() => useGatewayProjectTree([], [studioChat]))

    await waitFor(() => expect(result.current.tree[0]?.color).toBe('#f43f5e'))
    expect(request).toHaveBeenCalledWith('projects.list', { profile: 'research' })
    expect(getConnectionFor).not.toHaveBeenCalled()
  })

  it('merges full 22-project foreign gateway tree beyond the 50-row flat session page and disambiguates shared labels', () => {
    $connectionsRegistry.set({
      version: 2,
      primary: 'local',
      secureTokenStorage: true,
      connections: [
        { id: 'local', label: 'This device', kind: 'local', tokenSet: false, tokenPreview: null },
        { id: 'hermes-hub', label: 'hub (EC2)', kind: 'remote', tokenSet: true, tokenPreview: null }
      ]
    } as NonNullable<typeof $connectionsRegistry.value>)

    const localTree: SidebarProjectTree[] = [
      {
        id: '/Users/daveey/code/pr',
        label: 'pr',
        path: '/Users/daveey/code/pr',
        repos: [],
        sessionCount: 1,
        previewSessions: [makeSessionInfo({ id: 'local-pr-1', cwd: '/Users/daveey/code/pr', title: 'Local PR' })],
        sessionIds: ['local-pr-1']
      }
    ]

    const hubProjects: SidebarProjectTree[] = Array.from({ length: 22 }, (_, index) => {
      const name = index === 0 ? 'pr' : `hub-repo-${index}`
      const path = `/home/ubuntu/code/${name}`

      const row = makeSessionInfo({
        id: `hub-sess-${index}`,
        connection_id: 'hermes-hub',
        profile: 'default',
        cwd: path,
        git_repo_root: path,
        title: `Hub task ${index}`
      })

      return {
        id: path,
        label: name,
        path,
        isAuto: true,
        repos: [
          {
            id: path,
            label: name,
            path,
            sessionCount: 1,
            groups: [{ id: `${path}::branch::main`, isMain: true, label: 'main', path, sessions: [] }]
          }
        ],
        sessionCount: 1,
        previewSessions: [row],
        sessionIds: [row.id]
      }
    })

    $foreignGatewayProjectTrees.set(new Map([['hermes-hub', hubProjects]]))
    setShowAllProfiles(true)

    // Even with zero hub rows in the flat `live` session page, all 22 hub projects appear in All-Profiles!
    const { result } = renderHook(() => useGatewayProjectTree(localTree, []))

    expect(result.current.tree).toHaveLength(23)
    expect(result.current.tree[0].label).toBe('pr')

    const hubPr = result.current.tree.find(
      node => node.connectionId === 'hermes-hub' && node.path === '/home/ubuntu/code/pr'
    )

    expect(hubPr?.label).toBe('pr · hub (EC2)')

    // Entering the foreign gateway project overlays its previewSessions cleanly.
    const enteredRows = enteredProjectLiveRows(hubPr, [], result.current.owners)
    expect(enteredRows.map(s => s.id)).toEqual(['hub-sess-0'])

    // Switching back to single-profile mode must NOT leak cached `$foreignGatewayProjectTrees` into the tree!
    act(() => setShowAllProfiles(false))
    expect(result.current.tree.map(node => node.id)).toEqual(['/Users/daveey/code/pr'])
  })
})
