import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $activeGatewayProfile } from '@/store/profile'
import { resetPendingSessionMoves } from '@/store/project-session-move'
import { $sessions } from '@/store/session'
import { makeSessionInfo } from '@/test/session-info'
import type { ProjectInfo } from '@/types/hermes'

vi.mock('@/lib/desktop-fs', () => ({
  createRemoteDir: vi.fn(),
  desktopDefaultCwd: vi.fn(),
  isDesktopFsRemoteMode: vi.fn(() => false),
  selectDesktopPaths: vi.fn(),
  writeDesktopFileText: vi.fn()
}))

vi.mock('@/store/gateway', () => ({
  $gateway: atom(null),
  activeGateway: vi.fn(),
  activeGatewayConnectionId: vi.fn(() => null),
  ensureActiveGatewayOpen: vi.fn(),
  isActivePrimary: vi.fn(() => true)
}))

const fs = await import('@/lib/desktop-fs')
const createRemoteDir = vi.mocked(fs.createRemoteDir)

const gw = await import('@/store/gateway')
const activeGateway = vi.mocked(gw.activeGateway)
const ensureActiveGatewayOpen = vi.mocked(gw.ensureActiveGatewayOpen)

import { $projects, $projectTree } from '@/store/projects'
import { createProjectAndMoveSession, newProjectFolder } from '@/store/projects-create-and-move'

const makeProject = (overrides: Partial<ProjectInfo> = {}): ProjectInfo => ({
  archived: false,
  board_slug: null,
  color: null,
  created_at: 1,
  description: null,
  folders: [{ added_at: 1, is_primary: true, label: 'craftmax', path: '/home/ubuntu/code/craftmax' }],
  icon: null,
  id: 'p_craftmax',
  name: 'craftmax',
  primary_path: '/home/ubuntu/code/craftmax',
  slug: 'craftmax',
  ...overrides
})

describe('createProjectAndMoveSession', () => {
  const request = vi.fn()
  const gateway = { request }

  beforeEach(() => {
    resetPendingSessionMoves()
    request.mockReset()
    createRemoteDir.mockReset()
    createRemoteDir.mockResolvedValue('/home/ubuntu/code/craftmax')
    $activeGatewayProfile.set('default')
    activeGateway.mockReturnValue(gateway as never)
    ensureActiveGatewayOpen.mockResolvedValue(gateway as never)
    $projects.set([])
    $projectTree.set([
      {
        id: 'p_existing',
        label: 'existing',
        path: '/home/ubuntu/code/existing',
        repos: [],
        sessionCount: 1,
        previewSessions: [makeSessionInfo({ cwd: '/home/ubuntu/code/existing', id: 's1', profile: 'default' })]
      }
    ])
    $sessions.set([makeSessionInfo({ cwd: '/home/ubuntu/code/existing', id: 's1', profile: 'default' })])
  })

  afterEach(() => {
    resetPendingSessionMoves()
    activeGateway.mockReturnValue(null)
    ensureActiveGatewayOpen.mockResolvedValue(null)
    $projects.set([])
    $projectTree.set([])
    $sessions.set([])
  })

  it('builds ~/code/<slug> paths cleanly', () => {
    expect(newProjectFolder(' Craft Max! ')).toBe('~/code/craft-max')
    expect(newProjectFolder('craftmax')).toBe('~/code/craftmax')
  })

  it('creates ~/code/<slug> via createRemoteDir, registers the project, and moves the session into it', async () => {
    const created = makeProject()

    request.mockImplementation(async (method: string) => {
      if (method === 'projects.list') {
        return { active_id: null, projects: [] }
      }

      if (method === 'projects.create') {
        return { project: created }
      }

      if (method === 'session.workspace.move') {
        return { branch: null, cwd: created.primary_path, git_repo_root: null }
      }

      if (method === 'projects.tree') {
        return { projects: [] }
      }

      return {}
    })

    await createProjectAndMoveSession('s1', ' craftmax ', 'default')

    expect(request).toHaveBeenCalledWith('projects.list', { profile: 'default' })
    expect(createRemoteDir).toHaveBeenCalledWith('~/code/craftmax')
    expect(request).toHaveBeenCalledWith('projects.create', {
      name: 'craftmax',
      primary_path: '/home/ubuntu/code/craftmax',
      profile: 'default'
    })
    expect(request).toHaveBeenCalledWith('session.workspace.move', {
      cwd: '/home/ubuntu/code/craftmax',
      profile: 'default',
      session_key: 's1'
    })
    expect($projectTree.get().some(node => node.id === 'p_craftmax')).toBe(true)
    expect($sessions.get().find(s => s.id === 's1')?.cwd).toBe('/home/ubuntu/code/craftmax')
  })

  it('reuses an existing same-named project instead of creating a duplicate', async () => {
    const existing = makeProject({ id: 'p_same', name: 'Craftmax', slug: 'craftmax' })

    request.mockImplementation(async (method: string) => {
      if (method === 'projects.list') {
        return { active_id: null, projects: [existing] }
      }

      if (method === 'session.workspace.move') {
        return { branch: null, cwd: existing.primary_path, git_repo_root: null }
      }

      if (method === 'projects.tree') {
        return { projects: [] }
      }

      return {}
    })

    await createProjectAndMoveSession('s1', 'craftmax', 'default')

    expect(createRemoteDir).not.toHaveBeenCalled()
    expect(request).not.toHaveBeenCalledWith('projects.create', expect.anything())
    expect(request).toHaveBeenCalledWith('session.workspace.move', {
      cwd: '/home/ubuntu/code/craftmax',
      profile: 'default',
      session_key: 's1'
    })
  })

  it('falls back to the folder owner when projects.create reports a duplicate folder', async () => {
    const owner = makeProject({ id: 'p_deadbeef', name: 'Other Name', primary_path: '/home/ubuntu/code/craftmax' })

    request.mockImplementation(async (method: string) => {
      if (method === 'projects.list') {
        return { active_id: null, projects: [] }
      }

      if (method === 'projects.create') {
        throw new Error("folder already belongs to project 'Other Name' (p_deadbeef)")
      }

      if (method === 'projects.get') {
        return { project: owner }
      }

      if (method === 'session.workspace.move') {
        return { branch: null, cwd: owner.primary_path, git_repo_root: null }
      }

      if (method === 'projects.tree') {
        return { projects: [] }
      }

      return {}
    })

    await createProjectAndMoveSession('s1', 'craftmax', 'default')

    expect(request).toHaveBeenCalledWith('projects.get', { id: 'p_deadbeef', profile: 'default' })
    expect(request).toHaveBeenCalledWith('session.workspace.move', {
      cwd: '/home/ubuntu/code/craftmax',
      profile: 'default',
      session_key: 's1'
    })
  })

  it('does not pollute the new gateway stores if the active gateway switches mid-flight', async () => {
    const created = makeProject()

    request.mockImplementation(async (method: string) => {
      if (method === 'projects.list') {
        return { active_id: null, projects: [] }
      }

      if (method === 'projects.create') {
        activeGateway.mockReturnValue({ request: vi.fn() } as never)

        return { project: created }
      }

      if (method === 'session.workspace.move') {
        return { branch: null, cwd: created.primary_path, git_repo_root: null }
      }

      return {}
    })

    await createProjectAndMoveSession('s1', 'craftmax', 'default')

    expect(request).toHaveBeenCalledWith('session.workspace.move', {
      cwd: '/home/ubuntu/code/craftmax',
      profile: 'default',
      session_key: 's1'
    })
    expect($projectTree.get().some(node => node.id === 'p_craftmax')).toBe(false)
  })

  it('rejects an empty project name', async () => {
    await expect(createProjectAndMoveSession('s1', '   ', 'default')).rejects.toThrow()
    expect(request).not.toHaveBeenCalled()
  })
})
