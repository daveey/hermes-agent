// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { setApiRequestConnection } from '@/api/client'
import { useSessionListActions } from '@/app/session/hooks/use-session-list-actions'
import { SidebarProvider } from '@/components/ui/sidebar'
import type { SessionInfo, SidebarSessionsResponse } from '@/hermes'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $foreignGatewayProjectTrees, _resetForeignGatewayProjectTreesForTests } from '@/store/foreign-gateway-projects'
import { $pinnedSessionIds, requestSessionSearchFocus, setSidebarGrouping } from '@/store/layout'
import { $profiles, $showAllProfiles } from '@/store/profile'
import { $sessions } from '@/store/session'
import { makeSessionInfo } from '@/test/session-info'

import { ChatSidebar } from './index'

// End to end from the sidebar refresh into the grouped sidebar: only the API response is stubbed,
// the real refresh writes the real stores and the real ChatSidebar groups them.

const listSidebarSessions = vi.fn()

vi.mock('@/hermes', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  getCronJobs: async () => [],
  listSidebarSessions: (...args: unknown[]) => listSidebarSessions(...args)
}))

const noop = () => {}

const noopAsync = async () => {}

const chat = (id: string, profile: string): SessionInfo =>
  makeSessionInfo({ id, profile, title: `${id} title`, last_active: Date.now() / 1000 })

const page = (
  sessions: SessionInfo[],
  errors?: Array<{ error: string; profile: string }>
): SidebarSessionsResponse => ({
  recents: { sessions, ...(errors ? { errors } : {}) },
  cron: { sessions: [] },
  messaging: { sessions: [] }
})

function mountSidebar() {
  render(
    <MemoryRouter>
      <SidebarProvider>
        <ChatSidebar
          currentView="chat"
          onArchiveSession={noop}
          onBranchSession={noop}
          onDeleteSession={noop}
          onLoadMoreSessions={noop}
          onManageCronJob={noop}
          onNavigate={noop}
          onNewSessionInWorkspace={noop}
          onNewSessionSplit={noop}
          onResumeSession={noop}
          onRetrySessions={noopAsync}
          onTriggerCronJob={noopAsync}
        />
      </SidebarProvider>
    </MemoryRouter>
  )

  const { result } = renderHook(() => useSessionListActions({ profileScope: 'all' }))

  return async (response: SidebarSessionsResponse) => {
    listSidebarSessions.mockResolvedValueOnce(response)
    await act(async () => {
      await result.current.refreshSessions()
    })
  }
}

const groupIds = () =>
  [...window.document.querySelectorAll('[data-gateway-group]')].map(group => group.getAttribute('data-gateway-group'))

const group = (profile: string) =>
  window.document.querySelector(`[data-gateway-group='${JSON.stringify([null, profile])}']`) as HTMLElement | null

beforeEach(() => {
  listSidebarSessions.mockReset()
  setApiRequestConnection(null)
  $connectionsRegistry.set(null)
  $profiles.set([
    { name: 'default', is_default: true },
    { name: 'quiet', is_default: false },
    { name: 'work', is_default: false }
  ] as typeof $profiles.value)
  $showAllProfiles.set(true)
  setSidebarGrouping('profile')
})

afterEach(() => {
  cleanup()
  _resetForeignGatewayProjectTreesForTests()
  $pinnedSessionIds.set([])
  $showAllProfiles.set(false)
  $sessions.set([])
})

it('hides the empty section of a profile whose scan failed until a clean refresh reads it', async () => {
  const refresh = mountSidebar()

  await refresh(page([chat('one', 'default')], [{ error: 'database is locked', profile: 'work' }]))

  expect(groupIds().sort()).toEqual([JSON.stringify([null, 'default']), JSON.stringify([null, 'quiet'])])
  expect(within(group('quiet')!).getByText('No sessions yet')).toBeTruthy()
  expect(within(group('default')!).getByText('one title')).toBeTruthy()

  await refresh(page([chat('one', 'default')]))

  expect(groupIds().sort()).toEqual(
    [JSON.stringify([null, 'default']), JSON.stringify([null, 'quiet']), JSON.stringify([null, 'work'])].sort()
  )
  expect(within(group('work')!).getByText('No sessions yet')).toBeTruthy()
  expect(window.document.querySelectorAll('[data-gateway-group-empty]')).toHaveLength(2)
})

it('keeps the loaded rows of a profile whose next scan failed', async () => {
  const refresh = mountSidebar()

  await refresh(page([chat('one', 'default'), chat('kept', 'work')]))
  await refresh(page([chat('one', 'default')], [{ error: 'database is locked', profile: 'work' }]))

  expect(groupIds().sort()).toEqual(
    [JSON.stringify([null, 'default']), JSON.stringify([null, 'quiet']), JSON.stringify([null, 'work'])].sort()
  )
  expect(within(group('work')!).getByText('kept title')).toBeTruthy()
  expect(within(group('work')!).queryByText('No sessions yet')).toBeNull()
  expect(within(group('quiet')!).getByText('No sessions yet')).toBeTruthy()
})

it('renders server-pinned and locally-pinned foreign tree sessions in Pinned and finds ordinary foreign sessions in search', async () => {
  $connectionsRegistry.set({
    connections: [
      { id: 'local', kind: 'local', label: 'This device', tokenPreview: null, tokenSet: false },
      { id: 'hermes-hub', kind: 'remote', label: 'Hub', tokenPreview: null, tokenSet: false }
    ],
    primary: 'local',
    secureTokenStorage: true,
    version: 2
  } as NonNullable<typeof $connectionsRegistry.value>)

  const serverPinnedForeign = makeSessionInfo({
    id: 'hub-server-pin',
    connection_id: 'hermes-hub',
    profile: 'default',
    pinned: true,
    cwd: '/srv/app',
    title: 'Hub Server Pin'
  })
  const localPinnedForeign = makeSessionInfo({
    id: 'hub-local-pin',
    connection_id: 'hermes-hub',
    profile: 'default',
    cwd: '/srv/app',
    title: 'Hub Local Pin'
  })
  const ordinaryForeign = makeSessionInfo({
    id: 'hub-ordinary',
    connection_id: 'hermes-hub',
    profile: 'default',
    cwd: '/srv/app',
    title: 'Hub Ordinary Searchable'
  })

  $foreignGatewayProjectTrees.set(
    new Map([
      [
        'hermes-hub',
        [
          {
            id: '/srv/app',
            label: 'app',
            path: '/srv/app',
            repos: [],
            sessionCount: 3,
            previewSessions: [serverPinnedForeign, localPinnedForeign, ordinaryForeign],
            sessionIds: [serverPinnedForeign.id, localPinnedForeign.id, ordinaryForeign.id]
          }
        ]
      ]
    ])
  )
  $pinnedSessionIds.set([localPinnedForeign.id])
  setSidebarGrouping('project')

  mountSidebar()

  // Both server-pinned and locally-pinned foreign sessions render once each inside Pinned (before Projects),
  // while ordinaryForeign stays inside Projects (not duplicated into Pinned).
  const pinnedHeading = screen.getByText('Pinned')
  const projectsHeading = screen.getByText('Projects')
  const serverPinEl = screen.getByText('Hub Server Pin')
  const localPinEl = screen.getByText('Hub Local Pin')
  const ordinaryEl = screen.getByText('Hub Ordinary Searchable')

  expect(screen.getAllByText('Hub Server Pin')).toHaveLength(1)
  expect(screen.getAllByText('Hub Local Pin')).toHaveLength(1)
  expect(Boolean(pinnedHeading.compareDocumentPosition(serverPinEl) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)
  expect(Boolean(serverPinEl.compareDocumentPosition(projectsHeading) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)
  expect(Boolean(pinnedHeading.compareDocumentPosition(localPinEl) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)
  expect(Boolean(localPinEl.compareDocumentPosition(projectsHeading) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)
  expect(Boolean(projectsHeading.compareDocumentPosition(ordinaryEl) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)

  // Opening sidebar search resolves the excluded foreign ordinary session from tree snapshots cleanly.
  act(() => requestSessionSearchFocus())
  const searchInput = await waitFor(() => screen.getByPlaceholderText('Search sessions…') as HTMLInputElement)
  fireEvent.change(searchInput, { target: { value: 'Ordinary Searchable' } })
  expect(window.document.querySelector('[data-sessions-mode="search"]')).not.toBeNull()
  expect(screen.getByText('Hub Ordinary Searchable')).toBeTruthy()
})
