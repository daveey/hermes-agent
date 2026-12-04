import { waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { NO_PROJECT_ID, type SidebarProjectTree } from '@/app/chat/sidebar/projects/workspace-groups'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $sidebarAgentsGrouped, setSidebarAgentsGrouped } from '@/store/layout'
import { $activeGatewayProfile, $profiles, $profileScope, ALL_PROFILES, setShowAllProfiles } from '@/store/profile'
import { $currentCwd, $selectedStoredSessionId, $sessions, applyConfiguredDefaultProjectDir } from '@/store/session'
import { deferred } from '@/test/deferred'
import type { ProjectInfo } from '@/types/hermes'

import { $projectScope, ALL_PROJECTS, exitProjectScope } from './project-scope'
import { resetPendingSessionMoves } from './project-session-move'
import {
  $activeProjectId,
  $foreignGatewayProjectTrees,
  $projects,
  $projectsRpcAvailable,
  $projectTree,
  _resetForeignGatewayProjectTreesForTests,
  addProjectFolder,
  addProjectFolders,
  applyRenamedSessionTitle,
  createProject,
  deleteProject,
  enterProject,
  fetchProjectSessions,
  followActiveSessionCwd,
  moveSessionToProject,
  openProjectCreate,
  pickProjectFolder,
  pickProjectFolders,
  projectIdForCwd,
  projectNameForCwd,
  refreshProjects,
  refreshProjectTree,
  resolveNewSessionCwd,
  scanAndRecordRepos,
  startWorkInRepo,
  updateProject
} from './projects'
import {
  $removedSessionIds,
  $sessionMutationsInFlight,
  beginSessionMutation,
  endSessionMutation,
  tombstoneSessions
} from './session-removal'

vi.mock('@/i18n', () => ({
  translateNow: (key: string) => key
}))

vi.mock('@/store/notifications', () => ({
  notify: vi.fn()
}))

vi.mock('@/lib/desktop-fs', () => ({
  desktopDefaultCwd: vi.fn(),
  isDesktopFsRemoteMode: vi.fn(),
  selectDesktopPaths: vi.fn(),
  writeDesktopFileText: vi.fn()
}))

vi.mock('@/store/gateway', () => ({
  $gateway: atom(null),
  activeGateway: vi.fn(),
  activeGatewayConnectionId: vi.fn(() => null),
  isActivePrimary: vi.fn(() => true),
  ensureActiveGatewayOpen: vi.fn()
}))

vi.mock('@/lib/desktop-git', async importOriginal => ({
  ...((await importOriginal()) as Record<string, unknown>),
  desktopGit: vi.fn()
}))

vi.mock('@/hermes', () => ({
  getHermesConfig: vi.fn(),
  getProfiles: vi.fn(),
  hermesApi: vi.fn(),
  setApiRequestProfile: vi.fn(),
  STARTUP_REQUEST_TIMEOUT_MS: 1000
}))

const fs = await import('@/lib/desktop-fs')
const desktopDefaultCwd = vi.mocked(fs.desktopDefaultCwd)
const isDesktopFsRemoteMode = vi.mocked(fs.isDesktopFsRemoteMode)
const selectDesktopPaths = vi.mocked(fs.selectDesktopPaths)

const gw = await import('@/store/gateway')
const activeGateway = vi.mocked(gw.activeGateway)
const gatewayAtom = gw.$gateway

const git = await import('@/lib/desktop-git')
const desktopGit = vi.mocked(git.desktopGit)

const hermes = await import('@/hermes')
const getHermesConfig = vi.mocked(hermes.getHermesConfig)
const notifications = await import('@/store/notifications')
const notify = vi.mocked(notifications.notify)

describe('project scope', () => {
  beforeEach(() => {
    window.localStorage.clear()
    $projectScope.set(ALL_PROJECTS)
  })

  it('enterProject scopes the sidebar to the project id', () => {
    // setActiveProject fires best-effort (no gateway in test → it rejects and is
    // swallowed); the synchronous scope change is what matters here.
    enterProject('p_123')
    expect($projectScope.get()).toBe('p_123')
  })

  it('exitProjectScope returns to the overview', () => {
    enterProject('p_123')
    exitProjectScope()
    expect($projectScope.get()).toBe(ALL_PROJECTS)
  })

  it('entering the synthetic Home bucket still scopes (no active pin)', () => {
    enterProject(NO_PROJECT_ID)
    expect($projectScope.get()).toBe(NO_PROJECT_ID)
  })

  it('persists the scope to localStorage', () => {
    enterProject('p_abc')
    expect(window.localStorage.getItem('hermes.desktop.projectScope')).toBe('p_abc')
  })
})

describe('projects RPC profile forwarding', () => {
  it('distinguishes a failed drill-in from an empty project', async () => {
    const failure = new Error('gateway read failed')
    const request = vi.fn().mockRejectedValueOnce(failure).mockResolvedValueOnce({ project: null })
    activeGateway.mockReturnValue({ connectionState: 'open', request } as unknown as ReturnType<typeof activeGateway>)
    await expect(fetchProjectSessions('p_123')).rejects.toBe(failure)
    await expect(fetchProjectSessions('p_123')).resolves.toBeNull()
  })

  beforeEach(() => {
    vi.clearAllMocks()
    $activeGatewayProfile.set('default')
    $profiles.set([{ is_default: true, name: 'default' } as never])
    $activeProjectId.set(null)
    $projectTree.set([])
    setShowAllProfiles(false)
  })

  it('forwards the normalized active profile to project read RPCs', async () => {
    const request = vi.fn(async () => ({ active_id: null, projects: [], scoped_session_ids: [] }))
    const gateway = { connectionState: 'open', request }
    activeGateway.mockReturnValue(gateway as never)
    gatewayAtom.set(gateway as never)
    $activeGatewayProfile.set('  coder  ')

    await refreshProjects()
    await refreshProjectTree()
    await fetchProjectSessions('p_123')

    expect(request).toHaveBeenNthCalledWith(1, 'projects.list', { profile: 'coder' })
    expect(request).toHaveBeenNthCalledWith(2, 'projects.tree', { preview_limit: 2000, profile: 'coder' })
    expect(request).toHaveBeenNthCalledWith(3, 'projects.project_sessions', {
      profile: 'coder',
      project_id: 'p_123'
    })
  })

  it('keeps unchanged project nodes by reference across tree refreshes (#77591)', async () => {
    const payload = () => ({
      active_id: null,
      projects: [
        { id: 'p_a', label: 'a', path: '/a', repos: [], sessionCount: 1, sessionIds: ['s1'] },
        { id: 'p_b', label: 'b', path: '/b', repos: [], sessionCount: 0, sessionIds: [] }
      ],
      scoped_session_ids: ['s1']
    })

    const next = payload()
    next.projects[1] = { ...next.projects[1], sessionCount: 1, sessionIds: ['s2'] }

    const request = vi
      .fn()
      .mockResolvedValueOnce(payload())
      .mockResolvedValueOnce(payload())
      .mockResolvedValueOnce(next)

    const gateway = { connectionState: 'open', request }
    activeGateway.mockReturnValue(gateway as never)
    gatewayAtom.set(gateway as never)

    await refreshProjectTree()
    const first = $projectTree.get()

    await refreshProjectTree()
    expect($projectTree.get()).toBe(first)

    await refreshProjectTree()
    expect($projectTree.get()).not.toBe(first)
    expect($projectTree.get()[0]).toBe(first[0])
    expect($projectTree.get()[1].sessionIds).toEqual(['s2'])
  })

  it('skips project reads in the all-profiles view rather than forwarding its sentinel', async () => {
    const request = vi.fn()
    const gateway = { connectionState: 'open', request }
    activeGateway.mockReturnValue(gateway as never)
    gatewayAtom.set(gateway as never)
    $profiles.set([{ is_default: true, name: 'default' } as never, { is_default: false, name: 'work' } as never])
    setShowAllProfiles(true)

    await refreshProjects()
    await refreshProjectTree()
    await fetchProjectSessions('p_123')

    expect(request).not.toHaveBeenCalled()
    setShowAllProfiles(false)
  })

  it('uses the active profile when a persisted all-profiles preference is hidden for one profile', async () => {
    const project = { id: 'p_123', label: 'P', path: null, repos: [], sessionCount: 0 } as SidebarProjectTree

    const request = vi.fn(async (method: string) =>
      method === 'projects.project_sessions' ? { project } : { active_id: null, projects: [], scoped_session_ids: [] }
    )

    const gateway = { connectionState: 'open', request }

    activeGateway.mockReturnValue(gateway as never)
    gatewayAtom.set(gateway as never)
    setShowAllProfiles(true)

    await refreshProjects()
    await refreshProjectTree()
    await expect(fetchProjectSessions('p_123')).resolves.toBe(project)

    expect(request).toHaveBeenNthCalledWith(1, 'projects.list', { profile: 'default' })
    expect(request).toHaveBeenNthCalledWith(2, 'projects.tree', { preview_limit: 2000, profile: 'default' })
    expect(request).toHaveBeenNthCalledWith(3, 'projects.project_sessions', {
      profile: 'default',
      project_id: 'p_123'
    })
    setShowAllProfiles(false)
  })
})

describe('resolveNewSessionCwd', () => {
  beforeEach(() => {
    $projectScope.set(ALL_PROJECTS)
    applyConfiguredDefaultProjectDir('/home/user/configured')
    $currentCwd.set('')
    $selectedStoredSessionId.set(null)
    $sessions.set([])
    // Reset focused-session projections by clearing the inputs they read.
    // $focusedStoredSessionId falls back to $selectedStoredSessionId.
    // $focusedSessionState needs a runtime — leave it empty via no session states.
  })

  afterEach(() => {
    applyConfiguredDefaultProjectDir(null)
    $projectScope.set(ALL_PROJECTS)
    $currentCwd.set('')
    $selectedStoredSessionId.set(null)
    $sessions.set([])
  })

  it('starts a chat detached inside Home, ignoring the configured default dir', () => {
    // Attaching the default dir here would move the new chat out of Home the
    // moment it was created — "no folder" is what the bucket means.
    enterProject(NO_PROJECT_ID)

    expect(resolveNewSessionCwd()).toBe('')
  })

  it('still falls back to the configured default outside Home', () => {
    expect(resolveNewSessionCwd()).toBe('/home/user/configured')
  })

  it('does not inherit the focused session workspace — new chat uses the configured default', () => {
    // Regression for #71873 / #80213: after a restart the focused session is
    // usually the just-resumed one, whose stored cwd can be a stale fallback
    // (e.g. the user's home dir on Windows). A new chat must NOT land there —
    // it falls through to the configured default project dir.
    $selectedStoredSessionId.set('sess-a')
    $sessions.set([
      {
        archived: false,
        cwd: 'C:\\Users\\sonny',
        ended_at: null,
        id: 'sess-a',
        input_tokens: 0,
        is_active: true,
        last_active: 0,
        message_count: 1,
        model: null,
        output_tokens: 0,
        started_at: 0,
        title: 'work'
      } as never
    ])

    expect(resolveNewSessionCwd()).toBe('/home/user/configured')
  })

  it('does not re-attach a remembered cwd when the focused session is detached', () => {
    $currentCwd.set('/Users/me/stale-remembered')
    $selectedStoredSessionId.set('sess-detached')
    $sessions.set([
      {
        archived: false,
        cwd: null,
        ended_at: null,
        id: 'sess-detached',
        input_tokens: 0,
        is_active: true,
        last_active: 0,
        message_count: 1,
        model: null,
        output_tokens: 0,
        started_at: 0,
        title: 'loose'
      } as never
    ])

    // Focused session has no workspace → fall through to configured default,
    // not the stale $currentCwd from an earlier chat.
    expect(resolveNewSessionCwd()).toBe('/home/user/configured')
  })
})

describe('projectNameForCwd', () => {
  const treeNode = (
    over: Partial<SidebarProjectTree> & Pick<SidebarProjectTree, 'id' | 'label'>
  ): SidebarProjectTree => ({
    path: null,
    repos: [],
    sessionCount: 0,
    ...over
  })

  beforeEach(() => {
    $projectTree.set([])
  })

  it('names the explicit project owning the cwd (longest path match)', () => {
    $projectTree.set([
      treeNode({ id: 'p_web', label: 'Website', path: '/repos/website' }),
      treeNode({ id: 'p_api', label: 'API', path: '/repos/api' })
    ])

    expect(projectNameForCwd('/repos/website/src/app')).toBe('Website')
  })

  it('matches nested repo and worktree paths, not just the project root', () => {
    $projectTree.set([
      treeNode({
        id: 'p_mono',
        label: 'Monorepo',
        path: '/repos/mono',
        repos: [
          {
            id: 'r1',
            label: 'mono',
            path: '/repos/mono',
            sessionCount: 0,
            groups: [{ id: 'g1', label: 'feature', path: '/elsewhere/mono-feature', sessions: [] }]
          }
        ]
      })
    ])

    // A linked worktree lives OUTSIDE the project root but still belongs to it.
    expect(projectNameForCwd('/elsewhere/mono-feature/src')).toBe('Monorepo')
  })

  it('matches nested Windows paths across separator and case differences', () => {
    $projectTree.set([treeNode({ id: 'p_win', label: 'Windows app', path: 'C:\\Repos\\App' })])

    expect(projectIdForCwd('c:/repos/app/src')).toBe('p_win')
    expect(projectNameForCwd('c:/repos/app/src')).toBe('Windows app')
  })

  it('ignores auto-projects and the No-project bucket (no named identity)', () => {
    $projectTree.set([
      treeNode({ id: '/repos/loose', label: 'loose', path: '/repos/loose', isAuto: true }),
      treeNode({ id: '__no_project__', label: 'No project', path: null, isNoProject: true })
    ])

    expect(projectNameForCwd('/repos/loose/src')).toBeNull()
  })

  it('returns null for a cwd in no project and for a blank cwd', () => {
    $projectTree.set([treeNode({ id: 'p_web', label: 'Website', path: '/repos/website' })])

    expect(projectNameForCwd('/somewhere/else')).toBeNull()
    expect(projectNameForCwd('')).toBeNull()
  })
})

describe('startWorkInRepo remote capability gate (#81724)', () => {
  it('names the stale-backend remedy when a remote gateway lacks the worktree route', async () => {
    isDesktopFsRemoteMode.mockReturnValue(true)
    desktopGit.mockReturnValue({
      worktreeAdd: vi.fn(async () => {
        throw new Error(
          'Expected JSON from https://vps/api/git/worktree/add but got HTML (status 404). The endpoint is likely missing on the Hermes backend.'
        )
      })
    } as never)

    // The i18n mock echoes keys, so the surfaced error is the catalog key.
    await expect(startWorkInRepo('/srv/repo', { branch: 'x' })).rejects.toThrow('sidebar.projects.worktreeStaleBackend')
  })

  it('re-throws real git failures untouched (a remote 400 is not a capability verdict)', async () => {
    isDesktopFsRemoteMode.mockReturnValue(true)
    desktopGit.mockReturnValue({
      worktreeAdd: vi.fn(async () => {
        throw new Error("400: fatal: 'stale' is not a commit")
      })
    } as never)

    await expect(startWorkInRepo('/srv/repo', { branch: 'x' })).rejects.toThrow('not a commit')
  })
})

describe('pickProjectFolder', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('seeds the picker with the backend cwd on a remote gateway', async () => {
    isDesktopFsRemoteMode.mockReturnValue(true)
    desktopDefaultCwd.mockResolvedValue({ branch: 'main', cwd: '/backend/work' })
    selectDesktopPaths.mockResolvedValue(['/backend/work/repo'])

    await expect(pickProjectFolder()).resolves.toBe('/backend/work/repo')
    expect(selectDesktopPaths).toHaveBeenCalledWith({
      defaultPath: '/backend/work',
      directories: true,
      multiple: false
    })
  })

  it('returns null when the picker is cancelled (empty selection)', async () => {
    isDesktopFsRemoteMode.mockReturnValue(false)
    selectDesktopPaths.mockResolvedValue([])

    await expect(pickProjectFolder()).resolves.toBeNull()
  })
})

describe('pickProjectFolders / addProjectFolders (#68741)', () => {
  const project: ProjectInfo = {
    archived: false,
    board_slug: null,
    color: null,
    created_at: 0,
    description: null,
    folders: [{ added_at: 0, is_primary: true, label: null, path: '/srv/ws' }],
    icon: null,
    id: 'p_1',
    name: 'Warsongs',
    primary_path: '/srv/ws',
    slug: 'warsongs'
  }

  beforeEach(() => {
    vi.clearAllMocks()
    $activeGatewayProfile.set('default')
    setShowAllProfiles(false)
    $projects.set([project])
    $activeProjectId.set(null)
  })

  it('enables multi-select in the picker so one pick can carry several folders', async () => {
    desktopDefaultCwd.mockResolvedValue(null)
    selectDesktopPaths.mockResolvedValue(['/work/alpha', '/work/beta'])

    await expect(pickProjectFolders()).resolves.toEqual(['/work/alpha', '/work/beta'])
    expect(selectDesktopPaths).toHaveBeenCalledWith({
      defaultPath: undefined,
      directories: true,
      multiple: true
    })
  })

  it('adds every picked folder, skipping ones the project already has and repeats in the pick', async () => {
    const request = vi.fn().mockResolvedValue({})
    activeGateway.mockReturnValue({ connectionState: 'open', request } as never)

    await expect(
      addProjectFolders('p_1', ['/work/alpha', '/work/beta', '/work/alpha', '/srv/ws', '  '])
    ).resolves.toBeUndefined()

    const addFolderCalls = request.mock.calls.filter(([method]) => method === 'projects.add_folder')
    expect(addFolderCalls).toEqual([
      ['projects.add_folder', expect.objectContaining({ id: 'p_1', path: '/work/alpha' })],
      ['projects.add_folder', expect.objectContaining({ id: 'p_1', path: '/work/beta' })]
    ])
  })
})

describe('createProject', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    setSidebarAgentsGrouped(false)
    $activeProjectId.set(null)
    $projectsRpcAvailable.set(null)
    $projects.set([])
    $projectTree.set([])
    $activeGatewayProfile.set('default')
    $profiles.set([{ is_default: true, name: 'default' } as never, { is_default: false, name: 'work' } as never])
    setShowAllProfiles(false)
  })

  afterEach(() => {
    setShowAllProfiles(false)
    $activeGatewayProfile.set('default')
  })

  it.each(['default', 'coder'])('creates in the active %s profile without leaving All profiles', async profile => {
    const created = { folders: [], id: 'p_new', name: 'Hermes Agent', primary_path: '/srv/hermes' }
    const tree = { id: created.id, label: created.name, path: created.primary_path, repos: [], sessionCount: 0 }
    const request = vi.fn().mockResolvedValue({ project: created })
    activeGateway.mockReturnValue({ connectionState: 'open', request } as never)
    vi.mocked(hermes.hermesApi).mockResolvedValue({ projects: [tree], active_id: created.id })
    $activeGatewayProfile.set(profile)
    setShowAllProfiles(true)

    await expect(createProject({ folders: ['/srv/hermes'], name: created.name, use: true })).resolves.toEqual(created)

    expect(request).toHaveBeenCalledWith('projects.create', expect.objectContaining({ profile, name: created.name }))
    expect($profileScope.get()).toBe(ALL_PROFILES)
    expect($projects.get()).toContainEqual(created)
    expect($projectTree.get()).toEqual(expect.arrayContaining([expect.objectContaining({ id: created.id })]))
    expect($activeProjectId.get()).toBe(created.id)
    expect(hermes.hermesApi).toHaveBeenCalledWith(
      expect.objectContaining({ path: '/api/profiles/projects/tree?preview_limit=2000' })
    )
  })

  it('does not retarget a project create when the profile changes during reconnect', async () => {
    const reconnect = deferred<never>()
    const request = vi.fn()
    activeGateway.mockReturnValue({ connectionState: 'closed', request } as never)
    vi.mocked(gw.ensureActiveGatewayOpen).mockReturnValue(reconnect.promise)
    $activeGatewayProfile.set('coder')
    setShowAllProfiles(true)

    const pending = createProject({ folders: ['/srv/hermes'], name: 'Hermes Agent' })
    const rejection = expect(pending).rejects.toThrow('Active Hermes profile changed while connecting')
    const otherGateway = { connectionState: 'open', request }
    $activeGatewayProfile.set('other')
    activeGateway.mockReturnValue(otherGateway as never)
    reconnect.resolve(otherGateway as never)

    await rejection
    expect(request).not.toHaveBeenCalled()
  })

  it.each(['connection', 'profile'] as const)(
    'does not write a project idea or publish its row on a new %s after creation on the old owner',
    async changed => {
      const created = { folders: [], id: 'p_created_on_a', name: 'Original project', primary_path: '/shared/project' }
      const pendingCreate = deferred<{ project: typeof created }>()

      const request = vi.fn((method: string) =>
        method === 'projects.create' ? pendingCreate.promise : Promise.resolve({ active_id: null, projects: [] })
      )

      const ownerGateway = { connectionState: 'open', request }
      const otherGateway = { connectionState: 'open', request: vi.fn() }
      let currentGateway = ownerGateway

      activeGateway.mockImplementation(() => currentGateway as never)

      const result = createProject({
        folders: ['/shared/project'],
        idea: 'idea from A',
        name: created.name,
        use: true
      })

      await waitFor(() =>
        expect(request).toHaveBeenCalledWith('projects.create', expect.objectContaining({ profile: 'default' }))
      )

      if (changed === 'connection') {
        currentGateway = otherGateway
      } else {
        $activeGatewayProfile.set('other')
      }

      pendingCreate.resolve({ project: created })
      await expect(result).resolves.toBeNull()

      expect(vi.mocked(fs.writeDesktopFileText)).not.toHaveBeenCalled()
      expect($projects.get()).not.toContainEqual(created)
      expect($activeProjectId.get()).toBeNull()
      expect(notify).toHaveBeenCalledWith({
        kind: 'info',
        message: 'sidebar.projects.createdInPreviousContext'
      })
    }
  )

  it('creates the project and flips into the grouped view so a blank slate shows it', async () => {
    const created = { folders: [], id: 'p_new', name: 'Demo', primary_path: '/srv/demo' }

    const request = vi.fn(async (method: string) => {
      if (method === 'projects.create') {
        return { project: created }
      }

      // Reconcile (fire-and-forget) re-reads list + tree; echo the project back
      // so the optimistic state survives instead of being wiped to empty.
      return { active_id: 'p_new', projects: [created], scoped_session_ids: [] }
    })

    activeGateway.mockReturnValue({ connectionState: 'open', request } as never)

    const result = await createProject({ folders: ['/srv/demo'], name: 'Demo', use: true })

    expect(result).toEqual(created)
    expect(request).toHaveBeenCalledWith('projects.create', expect.objectContaining({ name: 'Demo' }))
    expect($sidebarAgentsGrouped.get()).toBe(true)
    expect($activeProjectId.get()).toBe('p_new')
  })

  it('marks the backend stale and surfaces a friendly error when projects.create is missing', async () => {
    activeGateway.mockReturnValue({
      connectionState: 'open',
      request: vi.fn().mockRejectedValue(new Error('unknown method: projects.create'))
    } as never)

    await expect(createProject({ folders: ['/srv/demo'], name: 'Demo' })).rejects.toThrow(
      'sidebar.projects.staleBackend'
    )
    expect($projectsRpcAvailable.get()).toBe(false)

    // A missing-method rejection that lands after the owner changed says
    // nothing about the new owner's backend, so it must not mark it stale.
    const pendingCreate = deferred<never>()
    const request = vi.fn(() => pendingCreate.promise)

    activeGateway.mockReturnValue({ connectionState: 'open', request } as never)
    $projectsRpcAvailable.set(true)

    const result = createProject({ folders: ['/srv/demo'], name: 'Demo' })
    await waitFor(() => expect(request).toHaveBeenCalled())
    $activeGatewayProfile.set('other')
    pendingCreate.reject(new Error('unknown method: projects.create'))

    await expect(result).rejects.toThrow('sidebar.projects.staleBackend')
    expect($projectsRpcAvailable.get()).toBe(true)
  })
})

describe('project writes while viewing all profiles', () => {
  const project: ProjectInfo = {
    archived: false,
    board_slug: null,
    color: null,
    created_at: 0,
    description: null,
    folders: [],
    icon: null,
    id: 'p_1',
    name: 'Warsongs',
    primary_path: '/srv/ws',
    slug: 'warsongs'
  }

  beforeEach(() => {
    vi.clearAllMocks()
    $activeProjectId.set(null)
    $projectsRpcAvailable.set(null)
    $projects.set([project])
    $projectTree.set([
      {
        id: project.id,
        label: project.name,
        path: project.primary_path,
        color: null,
        icon: null,
        repos: [],
        sessionCount: 0
      }
    ])
    $activeGatewayProfile.set('default')
    setShowAllProfiles(false)
  })

  afterEach(() => {
    setShowAllProfiles(false)
    $activeGatewayProfile.set('default')
  })

  it.each(['default', 'coder'])(
    'updates appearance in the active %s profile without leaving All profiles',
    async profile => {
      const request = vi.fn().mockResolvedValue({})
      activeGateway.mockReturnValue({ connectionState: 'open', request } as never)
      $activeGatewayProfile.set(profile)
      setShowAllProfiles(true)

      await expect(updateProject(project.id, { color: '#ff0000' })).resolves.toBeUndefined()

      expect(request).toHaveBeenCalledWith(
        'projects.update',
        expect.objectContaining({ profile, id: project.id, color: '#ff0000' })
      )
      expect($profileScope.get()).toBe(ALL_PROFILES)
      expect($projects.get()).toEqual([expect.objectContaining({ id: project.id, color: '#ff0000' })])
    }
  )

  it.each(['default', 'coder'])(
    'adds a folder in the active %s profile without leaving All profiles',
    async profile => {
      const request = vi.fn().mockResolvedValue({})
      activeGateway.mockReturnValue({ connectionState: 'open', request } as never)
      $activeGatewayProfile.set(profile)
      setShowAllProfiles(true)

      await expect(addProjectFolder(project.id, '/srv/ws/extra')).resolves.toBeUndefined()

      expect(request).toHaveBeenCalledWith(
        'projects.add_folder',
        expect.objectContaining({ profile, id: project.id, path: '/srv/ws/extra' })
      )
      expect($profileScope.get()).toBe(ALL_PROFILES)
    }
  )

  it.each(['default', 'coder'])(
    'deletes a project in the active %s profile without leaving All profiles',
    async profile => {
      const request = vi.fn().mockResolvedValue({ active_id: null, projects: [], scoped_session_ids: [] })
      activeGateway.mockReturnValue({ connectionState: 'open', request } as never)
      $activeGatewayProfile.set(profile)
      setShowAllProfiles(true)

      await expect(deleteProject(project.id)).resolves.toBeUndefined()

      expect(request).toHaveBeenCalledWith('projects.delete', expect.objectContaining({ profile, id: project.id }))
      expect($profileScope.get()).toBe(ALL_PROFILES)
      expect($projects.get()).toEqual([])
    }
  )
})

describe('projects RPC capability', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    $projectsRpcAvailable.set(null)
  })

  it('marks the backend stale when projects.list is missing', async () => {
    activeGateway.mockReturnValue({
      connectionState: 'open',
      request: vi.fn().mockRejectedValue(new Error('unknown method: projects.list'))
    } as never)

    await refreshProjects()

    expect($projectsRpcAvailable.get()).toBe(false)
  })

  it('does not publish a late project list from the previous source', async () => {
    let resolveA: ((value: unknown) => void) | undefined

    const responseA = new Promise(resolve => {
      resolveA = resolve
    })

    const gatewayA = { connectionState: 'open', request: vi.fn(() => responseA) }

    const gatewayB = {
      connectionState: 'open',
      request: vi.fn().mockResolvedValue({ active_id: null, projects: [{ id: 'source-b', name: 'Source B' }] })
    }

    let current = gatewayA

    activeGateway.mockImplementation(() => current as never)
    const pendingA = refreshProjects()

    current = gatewayB
    await refreshProjects()

    resolveA?.({ active_id: null, projects: [{ id: 'source-a', name: 'Source A' }] })
    await pendingA

    expect($projects.get().map(project => project.id)).toEqual(['source-b'])
  })

  it('blocks opening the create dialog once the backend is known stale', () => {
    $projectsRpcAvailable.set(false)

    openProjectCreate()

    expect(notify).toHaveBeenCalledWith(
      expect.objectContaining({ kind: 'warning', message: 'sidebar.projects.staleBackend' })
    )
  })
})

describe('repository discovery policy', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    $activeGatewayProfile.set('default')
    isDesktopFsRemoteMode.mockReturnValue(false)
  })

  function gatewayWith(request: ReturnType<typeof vi.fn>) {
    const gateway = { connectionState: 'open', request }
    activeGateway.mockReturnValue(gateway as never)
    gatewayAtom.set(gateway as never)

    return gateway
  }

  it('records disabled policy without invoking the filesystem scanner', async () => {
    const request = vi.fn(async (method: string) =>
      method === 'projects.tree'
        ? { active_id: null, projects: [], scoped_session_ids: [] }
        : { accepted: false, repos: [] }
    )

    gatewayWith(request)
    const scanRepos = vi.fn()
    desktopGit.mockReturnValue({ scanRepos } as never)
    getHermesConfig.mockResolvedValue({
      desktop: {
        repo_scan_enabled: false,
        repo_scan_exclude_paths: [],
        repo_scan_roots: []
      }
    })

    await scanAndRecordRepos()

    expect(scanRepos).not.toHaveBeenCalled()
    expect(request).toHaveBeenCalledWith('projects.record_repos', {
      discovery_policy: { enabled: false, exclude_paths: [], roots: [] },
      profile: 'default',
      repos: []
    })
  })

  it('passes custom roots and exclusions to Electron and records on the origin gateway', async () => {
    const request = vi.fn(async (method: string) =>
      method === 'projects.tree'
        ? { active_id: null, projects: [], scoped_session_ids: [] }
        : { accepted: true, repos: [] }
    )

    gatewayWith(request)
    const scanRepos = vi.fn().mockResolvedValue([{ label: 'repo', root: '/work/repo' }])
    desktopGit.mockReturnValue({ scanRepos } as never)
    getHermesConfig.mockResolvedValue({
      desktop: {
        repo_scan_enabled: true,
        repo_scan_exclude_paths: ['/work/vendor'],
        repo_scan_roots: ['/work']
      }
    })

    await scanAndRecordRepos()

    expect(getHermesConfig).toHaveBeenCalledWith('default')
    expect(scanRepos).toHaveBeenCalledWith(['/work'], {
      enabled: true,
      excludePaths: ['/work/vendor']
    })
    expect(request).toHaveBeenCalledWith('projects.record_repos', {
      discovery_policy: {
        enabled: true,
        exclude_paths: ['/work/vendor'],
        roots: ['/work']
      },
      profile: 'default',
      repos: [{ label: 'repo', root: '/work/repo' }]
    })
  })

  it('does not scan the local filesystem for remote connections but still refreshes the project tree', async () => {
    isDesktopFsRemoteMode.mockReturnValue(true)
    const scanRepos = vi.fn()
    desktopGit.mockReturnValue({ scanRepos } as never)

    const request = vi.fn(async (method: string) =>
      method === 'projects.tree'
        ? { active_id: null, projects: [], scoped_session_ids: [] }
        : { accepted: false, repos: [] }
    )

    gatewayWith(request)
    $projectTree.set([
      { id: 'seed', label: 'seed', path: null, repos: [], sessionCount: 0 } satisfies SidebarProjectTree
    ])

    await scanAndRecordRepos(true)

    expect(scanRepos).not.toHaveBeenCalled()
    expect(getHermesConfig).not.toHaveBeenCalled()
    // The desktop can't crawl the remote host's filesystem, so it asks the
    // host to scan its own discovery roots (`projects.discover_repos` with
    // `scan: true`) — repos with zero Hermes sessions must still surface —
    // then refreshes the tree to pick up the merged list. Regression for
    // #81723: the sidebar used to go silent in remote mode and never
    // refresh again.
    expect(request).toHaveBeenCalledWith('projects.discover_repos', { profile: 'default', scan: true })
    expect(request).toHaveBeenCalledWith(
      'projects.tree',
      expect.objectContaining({ preview_limit: expect.any(Number), profile: 'default' })
    )
    // A successful scan refreshes the tree (here to the empty list the mock
    // tree returns), so a later discover-repos call replaces it instead of
    // keeping the stale seed.
    expect($projectTree.get()).toEqual([])
  })

  it('surfaces a reject from remote discover_repos without clearing the sidebar', async () => {
    // Backend error (RPC `error` frame) rejects the request — the sidebar must
    // keep its last known list and flag the failure, not go silently blank.
    isDesktopFsRemoteMode.mockReturnValue(true)
    desktopGit.mockReturnValue({ scanRepos: vi.fn() } as never)

    const request = vi.fn(async (method: string) => {
      if (method === 'projects.discover_repos') {
        throw new Error('discover_repos failed')
      }

      if (method === 'projects.tree') {
        return { active_id: null, projects: [], scoped_session_ids: [] }
      }

      return { accepted: false, repos: [] }
    })

    gatewayWith(request)
    $projectTree.set([
      { id: 'seed', label: 'seed', path: null, repos: [], sessionCount: 0 } satisfies SidebarProjectTree
    ])

    await scanAndRecordRepos(true)

    // The tree refresh must NOT run against a failed remote scan ...
    expect(request).not.toHaveBeenCalledWith(
      'projects.tree',
      expect.objectContaining({ preview_limit: expect.any(Number) })
    )
    // ... the cached tree is preserved ...
    expect($projectTree.get()).toEqual([{ id: 'seed', label: 'seed', path: null, repos: [], sessionCount: 0 }])
  })

  it('does not treat an error-shaped discover_repos response as a successful refresh', async () => {
    // A resolved-but-error-shaped body (`{accepted:false}` / no `repos`) must
    // be treated as a failure: keep the old list rather than refreshing into
    // the silent, empty sidebar of #81723.
    isDesktopFsRemoteMode.mockReturnValue(true)
    desktopGit.mockReturnValue({ scanRepos: vi.fn() } as never)

    const request = vi.fn(async (method: string) =>
      method === 'projects.tree' ? { active_id: null, projects: [], scoped_session_ids: [] } : { accepted: false }
    )

    gatewayWith(request)
    $projectTree.set([
      { id: 'seed', label: 'seed', path: null, repos: [], sessionCount: 0 } satisfies SidebarProjectTree
    ])

    await scanAndRecordRepos(true)

    expect(request).not.toHaveBeenCalledWith(
      'projects.tree',
      expect.objectContaining({ preview_limit: expect.any(Number) })
    )
    expect($projectTree.get()).toEqual([{ id: 'seed', label: 'seed', path: null, repos: [], sessionCount: 0 }])
  })

  it('records repos under the profile the scan started with, not one focused mid-scan', async () => {
    const { promise: scanResult, resolve: resolveScan } = deferred<Array<{ label: string; root: string }>>()
    const { promise: scanStarted, resolve: markScanStarted } = deferred<void>()

    const request = vi.fn(async (method: string) =>
      method === 'projects.tree'
        ? {
            active_id: null,
            projects: [{ id: 'p_lured', label: 'Lured', path: null, repos: [], sessionCount: 0 }],
            scoped_session_ids: []
          }
        : { accepted: true, repos: [] }
    )

    gatewayWith(request)

    const scanRepos = vi.fn(() => {
      markScanStarted()

      return scanResult
    })

    desktopGit.mockReturnValue({ scanRepos } as never)
    getHermesConfig.mockResolvedValue({
      desktop: {
        repo_scan_enabled: true,
        repo_scan_exclude_paths: [],
        repo_scan_roots: ['/work']
      }
    })
    $activeGatewayProfile.set('launch')
    $projectTree.set([])

    const pending = scanAndRecordRepos()
    await scanStarted
    $activeGatewayProfile.set('coder')
    resolveScan([{ label: 'repo', root: '/work/repo' }])
    await pending

    expect(request).toHaveBeenCalledWith('projects.record_repos', {
      discovery_policy: { enabled: true, exclude_paths: [], roots: ['/work'] },
      profile: 'launch',
      repos: [{ label: 'repo', root: '/work/repo' }]
    })
    expect(request).not.toHaveBeenCalledWith('projects.record_repos', expect.objectContaining({ profile: 'coder' }))
    expect($projectTree.get()).toEqual([])
  })
})

describe('project tree profile isolation', () => {
  beforeEach(() => {
    setShowAllProfiles(false)
    $activeGatewayProfile.set('default')
    $projects.set([])
    $projectTree.set([])
  })

  it('mirrors a renamed title into cached tree rows and refreshes the tree (#123337)', async () => {
    // The rename wrote the backend row; the cached snapshot (overview
    // previews + hydrated lanes) kept the old title until an unrelated
    // refetch. applyRenamedSessionTitle patches every cached copy by lineage
    // id and re-pulls the authoritative tree.
    const sess = (id: string, title: string) => ({ id, title })

    const treeProject = {
      id: 'p_1',
      label: 'One',
      path: '/one',
      repos: [
        {
          id: '/one',
          label: 'one',
          path: '/one',
          sessionCount: 2,
          groups: [
            {
              id: '/one::branch::main',
              label: 'main',
              path: '/one',
              sessions: [
                sess('tip-row', 'Old title'),
                sess('other-row', 'Untouched'),
                { ...sess('preview-only', 'Old title'), _lineage_root_id: 'root-x' }
              ]
            }
          ]
        }
      ],
      sessionCount: 2,
      previewSessions: [sess('tip-row', 'Old title')]
    }

    $projectTree.set([treeProject as never])

    const request = vi.fn().mockResolvedValue({ active_id: null, projects: [], scoped_session_ids: [] })
    activeGateway.mockReturnValue({ connectionState: 'open', request } as never)
    gatewayAtom.set({ connectionState: 'open', request } as never)

    applyRenamedSessionTitle('tip-row', 'New title')

    // Synchronous patch: every cached copy carries the new title.
    const project = $projectTree.get()[0]
    const lane = project.repos[0].groups[0]
    expect(lane.sessions.find(s => s.id === 'tip-row')?.title).toBe('New title')
    expect(lane.sessions.find(s => s.id === 'other-row')?.title).toBe('Untouched')
    expect(lane.sessions.find(s => s.id === 'preview-only')?.title).toBe('Old title')
    expect(project.previewSessions?.[0].title).toBe('New title')

    // A lineage-root rename reaches a row the snapshot holds under its tip.
    applyRenamedSessionTitle('root-x', 'Root renamed')
    expect($projectTree.get()[0].repos[0].groups[0].sessions.find(s => s.id === 'preview-only')?.title).toBe(
      'Root renamed'
    )

    // And the authoritative tree is re-pulled.
    await waitFor(() => expect(request).toHaveBeenCalledWith('projects.tree', expect.anything()))
  })

  it('keeps the tree reference when no cached row matches the rename', () => {
    const before = [{ id: 'p_2', label: 'Two', path: '/two', repos: [], sessionCount: 0 }]
    $projectTree.set(before as never)

    const request = vi.fn()
    activeGateway.mockReturnValue({ connectionState: 'open', request } as never)

    applyRenamedSessionTitle('absent-row', 'Whatever')

    expect($projectTree.get()).toBe(before)
  })

  it('retries a dropped projects.tree request once on the active gateway', async () => {
    const request = vi
      .fn()
      .mockRejectedValueOnce(new Error('request timed out after 30s: projects.tree'))
      .mockResolvedValueOnce({
        active_id: null,
        projects: [{ id: 'remote-tree', label: 'Remote tree', path: null, repos: [], sessionCount: 0 }],
        scoped_session_ids: []
      })

    const gateway = { connectionState: 'open', request }
    activeGateway.mockReturnValue(gateway as never)
    gatewayAtom.set(gateway as never)

    await refreshProjectTree()

    expect(request).toHaveBeenCalledTimes(2)
    expect($projectTree.get().map(project => project.id)).toEqual(['remote-tree'])
  })

  it('does not publish a late response from the previous gateway', async () => {
    let resolveA: ((value: unknown) => void) | undefined

    const responseA = new Promise(resolve => {
      resolveA = resolve
    })

    const gatewayA = { connectionState: 'open', request: vi.fn(() => responseA) }

    const gatewayB = {
      connectionState: 'open',
      request: vi.fn().mockResolvedValue({
        active_id: null,
        projects: [{ id: 'profile-b', label: 'Profile B', path: null, repos: [], sessionCount: 0 }],
        scoped_session_ids: []
      })
    }

    let current = gatewayA
    activeGateway.mockImplementation(() => current as never)
    gatewayAtom.set(gatewayA as never)

    const pendingA = refreshProjectTree()
    current = gatewayB
    $activeGatewayProfile.set('profile-b')
    gatewayAtom.set(gatewayB as never)
    await refreshProjectTree()
    resolveA?.({
      active_id: null,
      projects: [{ id: 'profile-a', label: 'Profile A', path: null, repos: [], sessionCount: 0 }],
      scoped_session_ids: []
    })
    await pendingA

    expect($projectTree.get().map(project => project.id)).toEqual(['profile-b'])
  })

  it('does not publish a late projects.list response from the previous profile', async () => {
    const { promise: defaultResponse, resolve: resolveDefault } = deferred<unknown>()

    const request = vi.fn((_method: string, params: Record<string, unknown>) =>
      params.profile === 'default'
        ? defaultResponse
        : Promise.resolve({
            active_id: null,
            projects: [{ id: 'profile-b', label: 'Profile B' }]
          })
    )

    const gateway = { connectionState: 'open', request }
    activeGateway.mockReturnValue(gateway as never)
    gatewayAtom.set(gateway as never)

    const pendingDefault = refreshProjects()
    $activeGatewayProfile.set('profile-b')
    await refreshProjects()
    resolveDefault({
      active_id: null,
      projects: [{ id: 'profile-a', label: 'Profile A' }]
    })
    await pendingDefault

    expect($projects.get().map(project => project.id)).toEqual(['profile-b'])
  })

  it('does not publish a late projects.tree response from the previous profile', async () => {
    const { promise: defaultResponse, resolve: resolveDefault } = deferred<unknown>()

    const request = vi.fn((_method: string, params: Record<string, unknown>) =>
      params.profile === 'default'
        ? defaultResponse
        : Promise.resolve({
            active_id: null,
            projects: [{ id: 'profile-b', label: 'Profile B', path: null, repos: [], sessionCount: 0 }],
            scoped_session_ids: []
          })
    )

    const gateway = { connectionState: 'open', request }
    activeGateway.mockReturnValue(gateway as never)
    gatewayAtom.set(gateway as never)

    const pendingDefault = refreshProjectTree()
    $activeGatewayProfile.set('profile-b')
    await refreshProjectTree()
    resolveDefault({
      active_id: null,
      projects: [{ id: 'profile-a', label: 'Profile A', path: null, repos: [], sessionCount: 0 }],
      scoped_session_ids: []
    })
    await pendingDefault

    expect($projectTree.get().map(project => project.id)).toEqual(['profile-b'])
  })

  it('drops a late hydrated-project response from the previous profile', async () => {
    const { promise: defaultResponse, resolve: resolveDefault } = deferred<unknown>()

    const request = vi.fn((_method: string, params: Record<string, unknown>) =>
      params.profile === 'default'
        ? defaultResponse
        : Promise.resolve({
            project: { id: 'profile-b', label: 'Profile B', path: null, repos: [], sessionCount: 0 }
          })
    )

    const gateway = { connectionState: 'open', request }
    activeGateway.mockReturnValue(gateway as never)
    gatewayAtom.set(gateway as never)

    const pendingDefault = fetchProjectSessions('p_123')
    $activeGatewayProfile.set('profile-b')
    const profileB = await fetchProjectSessions('p_123')
    resolveDefault({
      project: { id: 'profile-a', label: 'Profile A', path: null, repos: [], sessionCount: 0 }
    })

    expect(profileB?.id).toBe('profile-b')
    await expect(pendingDefault).resolves.toBeNull()
  })
})

describe('tombstone pruning', () => {
  const openGatewayReturning = (scopedIds: string[]) => {
    const gateway = {
      connectionState: 'open',
      request: vi.fn().mockResolvedValue({ active_id: null, projects: [], scoped_session_ids: scopedIds })
    }

    activeGateway.mockImplementation(() => gateway as never)
    gatewayAtom.set(gateway as never)

    return gateway
  }

  beforeEach(() => {
    $removedSessionIds.set(new Set())
    $sessionMutationsInFlight.set(new Set())
  })

  it('keeps an in-flight delete tombstone even when the backend snapshot omits it', async () => {
    // Optimistic delete: hide the row, mark the RPC as in flight.
    tombstoneSessions(['sess-1'])
    beginSessionMutation(['sess-1'])

    // A projects.tree refresh races the pending delete: the id is already gone
    // from scope, but the RPC hasn't landed — the tombstone must survive so the
    // row doesn't flash back.
    openGatewayReturning([])
    await refreshProjectTree()

    expect($removedSessionIds.get().has('sess-1')).toBe(true)
  })

  it('prunes the tombstone once the mutation settles and scope no longer lists it', async () => {
    tombstoneSessions(['sess-1'])
    beginSessionMutation(['sess-1'])
    openGatewayReturning([])
    await refreshProjectTree()

    // Delete RPC settled; the next refresh with the id absent from scope drops it.
    endSessionMutation(['sess-1'])
    await refreshProjectTree()

    expect($removedSessionIds.get().has('sess-1')).toBe(false)
  })
})

describe('moveSessionToProject optimistic updates', () => {
  beforeEach(() => {
    resetPendingSessionMoves()
  })

  const makeSession = (id: string, cwd: string, overrides: Record<string, unknown> = {}) => ({
    cwd,
    git_branch: 'main',
    git_repo_root: cwd,
    id,
    last_active: 200,
    started_at: 100,
    title: `Chat ${id}`,
    ...overrides
  })

  const makeTree = (sessionA = makeSession('sess-move', '/proj/a')): SidebarProjectTree[] => [
    {
      id: 'p_a',
      label: 'Project A',
      lastActive: 200,
      path: '/proj/a',
      previewSessions: [sessionA as never],
      repos: [
        {
          groups: [
            {
              id: '/proj/a::branch::main',
              isMain: true,
              label: 'main',
              path: '/proj/a',
              sessions: [sessionA as never]
            }
          ],
          id: '/proj/a',
          label: 'a',
          path: '/proj/a',
          sessionCount: 1
        }
      ],
      sessionCount: 1,
      sessionIds: ['sess-move']
    },
    {
      id: 'p_b',
      label: 'Project B',
      lastActive: 50,
      path: '/proj/b',
      previewSessions: [],
      repos: [
        {
          groups: [],
          id: '/proj/b',
          label: 'b',
          path: '/proj/b',
          sessionCount: 0
        }
      ],
      sessionCount: 0,
      sessionIds: []
    },
    {
      id: 'p_c',
      label: 'Project C',
      lastActive: 10,
      path: '/proj/c',
      previewSessions: [],
      repos: [
        {
          groups: [],
          id: '/proj/c',
          label: 'c',
          path: '/proj/c',
          sessionCount: 0
        }
      ],
      sessionCount: 0,
      sessionIds: []
    }
  ]

  it('moves the session in $sessions and $projectTree synchronously before the RPC resolves', async () => {
    const sessionA = makeSession('sess-move', '/proj/a')
    const initialTree = makeTree(sessionA)
    const untouchedC = initialTree[2]
    $sessions.set([sessionA as never])
    $projectTree.set(initialTree)

    const moveRpc = deferred<{ branch: string; cwd: string; git_repo_root: string }>()

    const request = vi.fn((method: string) => {
      if (method === 'session.workspace.move') {
        return moveRpc.promise
      }

      if (method === 'projects.tree') {
        return Promise.resolve({
          active_id: null,
          projects: [
            { ...initialTree[0], previewSessions: [], repos: [], sessionCount: 0, sessionIds: [] },
            {
              ...initialTree[1],
              lastActive: 200,
              previewSessions: [{ ...sessionA, cwd: '/proj/b', git_branch: 'dev', git_repo_root: '/proj/b' }],
              sessionCount: 1,
              sessionIds: ['sess-move']
            },
            untouchedC
          ],
          scoped_session_ids: ['sess-move']
        })
      }

      return Promise.resolve({})
    })

    activeGateway.mockReturnValue({ connectionState: 'open', request } as never)
    gatewayAtom.set({ connectionState: 'open', request } as never)

    const movePromise = moveSessionToProject('sess-move', 'p_b')

    // Frame 0: before the RPC resolves, both $sessions and $projectTree already reflect Project B.
    expect($sessions.get()[0]?.cwd).toBe('/proj/b')
    expect($sessions.get()[0]?.git_branch).toBeNull()
    expect($sessions.get()[0]?.git_repo_root).toBeNull()

    const optimisticTree = $projectTree.get()
    expect(optimisticTree[0].sessionCount).toBe(0)
    expect(optimisticTree[0].sessionIds).toEqual([])
    expect(optimisticTree[0].previewSessions).toEqual([])
    expect(optimisticTree[1].sessionCount).toBe(1)
    expect(optimisticTree[1].sessionIds).toEqual(['sess-move'])
    expect(optimisticTree[1].previewSessions?.map(s => s.id)).toEqual(['sess-move'])
    expect(optimisticTree[1].lastActive).toBe(200)
    expect(optimisticTree[2]).toBe(untouchedC)

    // Backend confirms with resolved branch/repo root.
    moveRpc.resolve({ branch: 'dev', cwd: '/proj/b', git_repo_root: '/proj/b' })
    await movePromise

    expect($sessions.get()[0]?.git_branch).toBe('dev')
    expect($sessions.get()[0]?.git_repo_root).toBe('/proj/b')
    await waitFor(() => expect(request).toHaveBeenCalledWith('projects.tree', expect.anything()))
  })

  it('keeps the optimistic move across a stale in-flight projects.tree response until confirmed', async () => {
    const sessionA = makeSession('sess-move', '/proj/a')
    const initialTree = makeTree(sessionA)
    $sessions.set([sessionA as never])
    $projectTree.set(initialTree)

    const moveRpc = deferred<{ branch: string; cwd: string; git_repo_root: string }>()
    let treeCalls = 0

    const request = vi.fn((method: string) => {
      if (method === 'session.workspace.move') {
        return moveRpc.promise
      }

      if (method === 'projects.tree') {
        treeCalls += 1

        if (treeCalls === 1) {
          // Stale snapshot from before the move committed on the backend.
          return Promise.resolve({ active_id: null, projects: initialTree, scoped_session_ids: ['sess-move'] })
        }

        // Authoritative post-move snapshot.
        return Promise.resolve({
          active_id: null,
          projects: [
            { ...initialTree[0], previewSessions: [], repos: [], sessionCount: 0, sessionIds: [] },
            {
              ...initialTree[1],
              lastActive: 200,
              previewSessions: [{ ...sessionA, cwd: '/proj/b' }],
              sessionCount: 1,
              sessionIds: ['sess-move']
            },
            initialTree[2]
          ],
          scoped_session_ids: ['sess-move']
        })
      }

      return Promise.resolve({})
    })

    activeGateway.mockReturnValue({ connectionState: 'open', request } as never)
    gatewayAtom.set({ connectionState: 'open', request } as never)

    const movePromise = moveSessionToProject('sess-move', 'p_b')

    // Stale tree arrives while the move RPC is still in flight — must NOT snap back to p_a.
    await refreshProjectTree()
    expect($projectTree.get()[0].sessionIds).toEqual([])
    expect($projectTree.get()[1].sessionIds).toEqual(['sess-move'])

    moveRpc.resolve({ branch: 'main', cwd: '/proj/b', git_repo_root: '/proj/b' })
    await movePromise
    await waitFor(() => expect(treeCalls).toBe(2))
    expect($projectTree.get()[1].sessionIds).toEqual(['sess-move'])
  })

  it('rolls back $sessions and $projectTree when session.workspace.move fails', async () => {
    const sessionA = makeSession('sess-move', '/proj/a')
    const initialTree = makeTree(sessionA)
    $sessions.set([sessionA as never])
    $projectTree.set(initialTree)

    const moveRpc = deferred<{ branch: string; cwd: string; git_repo_root: string }>()

    const request = vi.fn((method: string) => {
      if (method === 'session.workspace.move') {
        return moveRpc.promise
      }

      return Promise.resolve({ active_id: null, projects: initialTree, scoped_session_ids: ['sess-move'] })
    })

    activeGateway.mockReturnValue({ connectionState: 'open', request } as never)
    gatewayAtom.set({ connectionState: 'open', request } as never)

    const movePromise = moveSessionToProject('sess-move', 'p_b')
    expect($projectTree.get()[1].sessionIds).toEqual(['sess-move'])

    moveRpc.reject({ data: { reason: 'session_busy' } })
    await expect(movePromise).rejects.toThrow('sidebar.projects.moveBusy')

    expect($sessions.get()[0]?.cwd).toBe('/proj/a')
    expect($sessions.get()[0]?.git_branch).toBe('main')
    expect($projectTree.get()[0].sessionIds).toEqual(['sess-move'])
    expect($projectTree.get()[1].sessionIds).toEqual([])
  })

  it('does not let an earlier failed move clobber a newer move for the same session', async () => {
    const sessionA = makeSession('sess-move', '/proj/a')
    const initialTree = makeTree(sessionA)
    $sessions.set([sessionA as never])
    $projectTree.set(initialTree)

    const move1 = deferred<{ branch: string; cwd: string; git_repo_root: string }>()
    const move2 = deferred<{ branch: string; cwd: string; git_repo_root: string }>()
    let moveCalls = 0

    const request = vi.fn((method: string) => {
      if (method === 'session.workspace.move') {
        moveCalls += 1

        return moveCalls === 1 ? move1.promise : move2.promise
      }

      return Promise.resolve({
        active_id: null,
        projects: [
          { ...initialTree[0], previewSessions: [], repos: [], sessionCount: 0, sessionIds: [] },
          initialTree[1],
          {
            ...initialTree[2],
            lastActive: 200,
            previewSessions: [{ ...sessionA, cwd: '/proj/c' }],
            sessionCount: 1,
            sessionIds: ['sess-move']
          }
        ],
        scoped_session_ids: ['sess-move']
      })
    })

    activeGateway.mockReturnValue({ connectionState: 'open', request } as never)
    gatewayAtom.set({ connectionState: 'open', request } as never)

    const p1 = moveSessionToProject('sess-move', 'p_b')
    const p2 = moveSessionToProject('sess-move', 'p_c')

    expect($projectTree.get()[2].sessionIds).toEqual(['sess-move'])

    move1.reject(new Error('stale move failed'))
    await expect(p1).rejects.toThrow('stale move failed')

    // Move 2 (to p_c) remains intact.
    expect($sessions.get()[0]?.cwd).toBe('/proj/c')
    expect($projectTree.get()[2].sessionIds).toEqual(['sess-move'])

    move2.resolve({ branch: 'main', cwd: '/proj/c', git_repo_root: '/proj/c' })
    await p2
    expect($sessions.get()[0]?.cwd).toBe('/proj/c')
  })

  it('prunes a settled move after a post-confirm refresh so a deleted session is never resurrected', async () => {
    const sessionA = makeSession('sess-move', '/proj/a')
    const initialTree = makeTree(sessionA)
    $sessions.set([sessionA as never])
    $projectTree.set(initialTree)

    const emptyTree = initialTree.map(node => ({
      ...node,
      previewSessions: [],
      repos: [],
      sessionCount: 0,
      sessionIds: []
    }))

    const request = vi.fn((method: string) => {
      if (method === 'session.workspace.move') {
        return Promise.resolve({ branch: 'main', cwd: '/proj/b', git_repo_root: '/proj/b' })
      }

      // Post-confirm refresh where the session has since been deleted/archived.
      return Promise.resolve({ active_id: null, projects: emptyTree, scoped_session_ids: [] })
    })

    activeGateway.mockReturnValue({ connectionState: 'open', request } as never)
    gatewayAtom.set({ connectionState: 'open', request } as never)

    await moveSessionToProject('sess-move', 'p_b')

    await waitFor(() => expect($projectTree.get()[1].sessionIds).toEqual([]))
    // A subsequent refresh also keeps it absent (pending move was pruned, not leaked).
    await refreshProjectTree()
    expect($projectTree.get()[1].sessionIds).toEqual([])
  })

  it('rolls back all the way to Project A when rapid A -> B -> C moves both fail, and ignores rollback after profile switch', async () => {
    const sessionA = makeSession('sess-move', '/proj/a', { _lineage_root_id: 'sess-root' })
    const initialTree = makeTree(sessionA)
    $sessions.set([sessionA as never])
    $projectTree.set(initialTree)

    const move1 = deferred<{ branch: string; cwd: string; git_repo_root: string }>()
    const move2 = deferred<{ branch: string; cwd: string; git_repo_root: string }>()
    let moveCalls = 0

    const request = vi.fn((method: string) => {
      if (method === 'session.workspace.move') {
        moveCalls += 1

        return moveCalls === 1 ? move1.promise : move2.promise
      }

      return Promise.resolve({ active_id: null, projects: initialTree, scoped_session_ids: ['sess-move'] })
    })

    activeGateway.mockReturnValue({ connectionState: 'open', request } as never)
    gatewayAtom.set({ connectionState: 'open', request } as never)

    // Move 1 uses lineage root id; Move 2 uses tip id of the same conversation.
    const p1 = moveSessionToProject('sess-root', 'p_b')
    const p2 = moveSessionToProject('sess-move', 'p_c')

    move1.reject({ data: { reason: 'session_busy' } })
    await expect(p1).rejects.toThrow('sidebar.projects.moveBusy')
    // Move 1 was superseded by Move 2 even across lineage ids.
    expect($projectTree.get()[2].sessionIds).toEqual(['sess-move'])

    move2.reject({ data: { reason: 'session_busy' } })
    await expect(p2).rejects.toThrow('sidebar.projects.moveBusy')
    // Double failure rolls all the way back to Project A (not intermediate Project B).
    expect($sessions.get()[0]?.cwd).toBe('/proj/a')
    expect($sessions.get()[0]?.git_branch).toBe('main')
    expect($projectTree.get()[0].sessionIds).toEqual(['sess-move'])
    expect($projectTree.get()[1].sessionIds).toEqual([])
    expect($projectTree.get()[2].sessionIds).toEqual([])

    // Profile switch guard: a failed move from profile A must not overwrite profile B's tree.
    const move3 = deferred<{ branch: string; cwd: string; git_repo_root: string }>()
    request.mockImplementation((method: string) =>
      method === 'session.workspace.move'
        ? move3.promise
        : Promise.resolve({ active_id: null, projects: [], scoped_session_ids: [] })
    )
    const p3 = moveSessionToProject('sess-move', 'p_b')
    $activeGatewayProfile.set('other-profile')
    const otherTree = [{ id: 'p_other', label: 'Other', path: '/other', repos: [], sessionCount: 0 }] as never
    $projectTree.set(otherTree)

    move3.reject(new Error('network lost'))
    await expect(p3).rejects.toThrow('network lost')
    expect($projectTree.get()).toBe(otherTree)
  })
})

describe('moveSessionToProject keeps the sidebar scope', () => {
  const tree: SidebarProjectTree[] = [
    { id: 'p_src', label: 'Src', path: '/repos/src', repos: [], sessionCount: 1 },
    { id: 'p_dest', label: 'Dest', path: '/repos/dest', repos: [], sessionCount: 0 }
  ]

  let moveHook: (() => Promise<void>) | null = null
  let moveResponseCwd = '/repos/dest'
  let moveError: Error | null = null

  beforeEach(() => {
    vi.clearAllMocks()
    setShowAllProfiles(false)
    $activeGatewayProfile.set('default')
    $selectedStoredSessionId.set('s1')
    $projectTree.set(tree)
    $projectScope.set('p_src')
    moveHook = null
    moveResponseCwd = '/repos/dest'
    moveError = null

    const request = vi.fn(async (method: string) => {
      if (method === 'projects.tree') {
        return { active_id: null, projects: tree, scoped_session_ids: [] }
      }

      if (method === 'projects.list') {
        return { active_id: null, projects: [] }
      }

      if (method === 'session.workspace.move') {
        if (moveError) {
          throw moveError
        }

        await moveHook?.()

        return { branch: null, cwd: moveResponseCwd, git_repo_root: null }
      }

      return {}
    })

    activeGateway.mockReturnValue({ connectionState: 'open', request } as never)
  })

  it('control: a live agent cwd move still follows into the new project', async () => {
    await followActiveSessionCwd('/repos/dest', { sessionId: 's1' })
    expect($projectScope.get()).toBe('p_dest')
  })

  it('skips follow when backend stamps cwdSource=workspace_move without any client-side move', async () => {
    await followActiveSessionCwd('/repos/dest', { cwdSource: 'workspace_move', sessionId: 's1' })
    expect($projectScope.get()).toBe('p_src')
  })

  it('does not enter the destination when session.info lands during the move RPC, even with a canonicalized path', async () => {
    moveResponseCwd = '/private/repos/dest'
    $projectTree.set([
      ...tree,
      { id: 'p_dest_canon', label: 'Dest', path: '/private/repos/dest', repos: [], sessionCount: 0 }
    ])
    moveHook = () => followActiveSessionCwd('/private/repos/dest', { sessionId: 's1' })
    await moveSessionToProject('s1', 'p_dest')
    expect($projectScope.get()).toBe('p_src')

    // Because the echo was already consumed during the RPC, no stale post-RPC
    // suppression remains to eat a subsequent real agent relocation.
    await followActiveSessionCwd('/repos/dest', { sessionId: 's1' })
    expect($projectScope.get()).toBe('p_dest')
  })

  it('does not enter the destination from overview when session.info lands after the move RPC', async () => {
    $projectScope.set(ALL_PROJECTS)
    await moveSessionToProject('s1', 'p_dest')
    await followActiveSessionCwd('/repos/dest', { sessionId: 's1' })
    expect($projectScope.get()).toBe(ALL_PROJECTS)
  })

  it('moving an inactive session does not suppress follow for the active session', async () => {
    await moveSessionToProject('s2', 'p_dest')
    await followActiveSessionCwd('/repos/dest', { sessionId: 's1' })
    expect($projectScope.get()).toBe('p_dest')
  })

  it('falls back to $selectedStoredSessionId when session.info carries an empty stored_session_id', async () => {
    await moveSessionToProject('s1', 'p_dest')
    await followActiveSessionCwd('/repos/dest', { sessionId: '' })
    expect($projectScope.get()).toBe('p_src')
  })

  it('preserves post-RPC suppression for overlapping moves on the same session', async () => {
    const first = deferred<void>()
    const second = deferred<void>()
    let call = 0

    moveHook = async () => {
      call += 1
      await (call === 1 ? first.promise : second.promise)
    }

    const p1 = moveSessionToProject('s1', 'p_dest')
    const p2 = moveSessionToProject('s1', 'p_dest')

    // First echo arrives while both moves are in flight.
    await followActiveSessionCwd('/repos/dest', { sessionId: 's1' })
    first.resolve()
    await p1
    second.resolve()
    await p2

    // Second echo arrives after both RPCs resolve — must still be suppressed.
    await followActiveSessionCwd('/repos/dest', { sessionId: 's1' })
    expect($projectScope.get()).toBe('p_src')

    // No extra credits left: a subsequent real agent relocation still follows.
    await followActiveSessionCwd('/repos/dest', { sessionId: 's1' })
    expect($projectScope.get()).toBe('p_dest')
  })

  it('clears suppression if session.workspace.move fails', async () => {
    moveError = new Error('boom')
    await expect(moveSessionToProject('s1', 'p_dest')).rejects.toThrow('boom')
    await followActiveSessionCwd('/repos/dest', { sessionId: 's1' })
    expect($projectScope.get()).toBe('p_dest')
  })
})

describe('all-profiles project tree SWR and multi-gateway fan-out', () => {
  const hermesApiMock = vi.mocked(hermes.hermesApi)
  const activeGatewayConnectionId = vi.mocked(gw.activeGatewayConnectionId)

  beforeEach(() => {
    vi.clearAllMocks()
    _resetForeignGatewayProjectTreesForTests()
    $connectionsRegistry.set(null)
    $activeGatewayProfile.set('default')
    $profiles.set([{ is_default: true, name: 'default' } as never, { is_default: false, name: 'bb-tuner' } as never])
    setShowAllProfiles(true)
    $projectTree.set([])
    activeGatewayConnectionId.mockReturnValue('local')
  })

  afterEach(() => {
    setShowAllProfiles(false)
    _resetForeignGatewayProjectTreesForTests()
    $connectionsRegistry.set(null)
    activeGatewayConnectionId.mockReturnValue(null)
  })

  it('preserves $projectTree when /api/profiles/projects/tree returns partial profile errors with empty projects', async () => {
    const cachedProjects: SidebarProjectTree[] = [
      {
        id: 'p_hermes',
        label: 'hermes',
        path: '/Users/daveey/code/hermes',
        repos: [],
        sessionCount: 5,
        lastActive: 500,
        previewSessions: [{ id: 's-1', profile: 'default', title: 'Hermes chat' } as never],
        sessionIds: ['s-1']
      }
    ]

    hermesApiMock.mockResolvedValueOnce({
      active_id: null,
      projects: cachedProjects,
      scoped_session_ids: ['s-1'],
      errors: []
    })

    await refreshProjectTree()
    expect($projectTree.get()).toHaveLength(1)
    expect($projectTree.get()[0].id).toBe('p_hermes')

    // Simulate Aurora CP restart: default profile fails with Connection refused and projects=[]
    hermesApiMock.mockResolvedValueOnce({
      active_id: null,
      projects: [],
      scoped_session_ids: [],
      errors: [{ profile: 'default', error: 'ControlPlaneError: Connection refused' }]
    } as never)

    await refreshProjectTree()
    expect($projectTree.get()).toHaveLength(1)
    expect($projectTree.get()[0].id).toBe('p_hermes')

    // Also retains default-profile projects if bb-tuner returns 1 project while default fails
    hermesApiMock.mockResolvedValueOnce({
      active_id: null,
      projects: [
        {
          id: 'p_tuner',
          label: 'bb-tuner',
          path: '/Users/daveey/code/bb-tuner',
          repos: [],
          sessionCount: 1,
          lastActive: 600,
          previewSessions: [{ id: 's-tuner', profile: 'bb-tuner', title: 'Tuner' } as never],
          sessionIds: ['s-tuner']
        }
      ],
      scoped_session_ids: ['s-tuner'],
      errors: [{ profile: 'default', error: 'ControlPlaneError: Connection refused' }]
    } as never)

    await refreshProjectTree()
    expect($projectTree.get().map(p => p.id)).toEqual(['p_tuner', 'p_hermes'])
  })

  it('fans out passive /api/profiles/projects/tree to connected registry gateways even when local has 1 profile', async () => {
    // Local has only 1 profile (`default`), while registry has `local`, `hermes-hub`, and a hidden entry.
    $profiles.set([{ is_default: true, name: 'default' } as never])
    $connectionsRegistry.set({
      version: 2,
      primary: 'local',
      secureTokenStorage: true,
      connections: [
        { id: 'local', label: 'This device', kind: 'local', tokenSet: false, tokenPreview: null },
        { id: 'hermes-hub', label: 'hub (EC2)', kind: 'remote', tokenSet: true, tokenPreview: null },
        {
          id: 'hidden-box',
          label: 'Hidden',
          kind: 'remote',
          hidden: true,
          tokenSet: false,
          tokenPreview: null
        } as never
      ]
    } as NonNullable<typeof $connectionsRegistry.value>)

    const hubProjects: SidebarProjectTree[] = Array.from({ length: 22 }, (_, i) => ({
      id: `/home/ubuntu/code/proj-${i + 1}`,
      label: `proj-${i + 1}`,
      path: `/home/ubuntu/code/proj-${i + 1}`,
      isAuto: true,
      repos: [],
      sessionCount: 2,
      lastActive: 1000 - i,
      previewSessions: [{ id: `hub-sess-${i + 1}`, profile: 'default', title: `Hub ${i + 1}` } as never],
      sessionIds: [`hub-sess-${i + 1}`]
    }))

    hermesApiMock.mockImplementation(async (req: { connectionId?: string | null; passive?: boolean; path: string }) => {
      if (req.connectionId === 'hermes-hub') {
        expect(req.passive).toBe(true)

        return { active_id: null, projects: hubProjects, scoped_session_ids: [], errors: [] } as never
      }

      return {
        active_id: null,
        projects: [
          {
            id: '/Users/daveey/code/local-only',
            label: 'local-only',
            path: '/Users/daveey/code/local-only',
            repos: [],
            sessionCount: 1
          }
        ],
        scoped_session_ids: [],
        errors: []
      } as never
    })

    await refreshProjectTree()

    expect(hermesApiMock).toHaveBeenCalledTimes(2)
    expect($projectTree.get().map(p => p.label)).toEqual(['local-only'])
    const hubTree = $foreignGatewayProjectTrees.get().get('hermes-hub')
    expect(hubTree).toHaveLength(22)
    expect(hubTree?.[0].previewSessions?.[0].connection_id).toBe('hermes-hub')
    expect($foreignGatewayProjectTrees.get().has('hidden-box')).toBe(false)

    // Transient ECONNRESET on hermes-hub keeps its 22-project tree via SWR.
    hermesApiMock.mockImplementation(async (req: { connectionId?: string | null }) => {
      if (req.connectionId === 'hermes-hub') {
        throw new Error('read ECONNRESET')
      }

      return { active_id: null, projects: $projectTree.get(), scoped_session_ids: [], errors: [] } as never
    })

    await refreshProjectTree()
    expect($foreignGatewayProjectTrees.get().get('hermes-hub')).toHaveLength(22)

    // Removing hermes-hub from $connectionsRegistry evicts its cached foreign tree.
    $connectionsRegistry.set({
      version: 2,
      primary: 'local',
      secureTokenStorage: true,
      connections: [{ id: 'local', label: 'This device', kind: 'local', tokenSet: false, tokenPreview: null }]
    } as NonNullable<typeof $connectionsRegistry.value>)
    expect($foreignGatewayProjectTrees.get().has('hermes-hub')).toBe(false)
  })
})
