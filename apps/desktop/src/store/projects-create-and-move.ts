import { translateNow } from '@/i18n'
import { createRemoteDir } from '@/lib/desktop-fs'
import { activeGateway, activeGatewayConnectionId, ensureActiveGatewayOpen } from '@/store/gateway'
import { $activeGatewayProfile, ALL_PROFILES, normalizeProfileKey } from '@/store/profile'
import {
  $projects,
  $projectTree,
  moveSessionToProject,
  projectRootCwd,
  refreshProjects,
  refreshProjectTree,
  withMoveFollowSuppressed
} from '@/store/projects'
import { DUPLICATE_FOLDER_RE, labelKey, newProjectFolder } from '@/store/projects-move-paths'
import { sessionMatchesStoredId, setSessions } from '@/store/session'
import type { ProjectInfo, ProjectsPayload } from '@/types/hermes'

export { newProjectFolder }

type PinnedGateway = NonNullable<Awaited<ReturnType<typeof ensureActiveGatewayOpen>>>

interface WorkspaceMovePayload {
  branch?: null | string
  cwd?: string
  git_repo_root?: null | string
}

function resolveProjectProfile(profile?: null | string): string {
  const explicit = profile?.trim()

  if (explicit) {
    return explicit
  }

  const active = normalizeProfileKey($activeGatewayProfile.get())

  if (!active || active === ALL_PROFILES) {
    throw new Error('Projects are unavailable while viewing all profiles')
  }

  return active
}

function projectPath(project: ProjectInfo | null | undefined): string {
  return project?.primary_path || project?.folders?.[0]?.path || ''
}

function registerProjectOptimistically(project: ProjectInfo): void {
  if (!$projects.get().some(item => item.id === project.id)) {
    $projects.set([...$projects.get(), project])
  }

  if (!$projectTree.get().some(node => node.id === project.id)) {
    $projectTree.set([
      {
        color: project.color ?? null,
        icon: project.icon ?? null,
        id: project.id,
        isAuto: false,
        label: project.name || project.id,
        path: projectPath(project) || null,
        previewSessions: [],
        repos: [],
        sessionCount: 0
      },
      ...$projectTree.get()
    ])
  }
}

async function createOrFindOwnerProject(
  gateway: PinnedGateway,
  label: string,
  profile: string
): Promise<{ createdNew: boolean; cwd: string; project: ProjectInfo | null }> {
  const folder = newProjectFolder(label)
  const createdFolder = await createRemoteDir(folder)

  try {
    const created = await gateway.request<{ project: null | ProjectInfo }>('projects.create', {
      name: label,
      primary_path: createdFolder,
      profile
    })

    return { createdNew: true, cwd: projectPath(created.project) || createdFolder, project: created.project ?? null }
  } catch (error) {
    const owner = DUPLICATE_FOLDER_RE.exec(String((error as Error)?.message ?? error))?.[1]

    if (!owner) {
      throw error
    }

    const found = await gateway.request<{ project: null | ProjectInfo }>('projects.get', { id: owner, profile })
    const ownerPath = projectPath(found.project)

    if (!ownerPath) {
      throw error
    }

    return { createdNew: false, cwd: ownerPath, project: found.project ?? null }
  }
}

async function fallbackMoveSession(
  gateway: PinnedGateway,
  sessionId: string,
  cwd: string,
  profile: null | string | undefined,
  stillOnGateway: () => boolean
): Promise<void> {
  const res = await withMoveFollowSuppressed(sessionId, () =>
    gateway.request<WorkspaceMovePayload>('session.workspace.move', {
      cwd,
      session_key: sessionId,
      ...(profile ? { profile } : {})
    })
  ).catch((err: unknown) => {
    throw (err as { data?: { reason?: string } })?.data?.reason === 'session_busy'
      ? new Error(translateNow('sidebar.projects.moveBusy'))
      : err
  })

  if (!stillOnGateway()) {
    return
  }

  const moved = res.cwd || cwd

  setSessions(prev =>
    prev.map(s =>
      sessionMatchesStoredId(s, sessionId)
        ? { ...s, cwd: moved, git_branch: res.branch ?? null, git_repo_root: res.git_repo_root ?? null }
        : s
    )
  )
  void refreshProjectTree()
}

// ⌘⇧P "+ Create project": create a new project named `name` with an empty
// `~/code/<slug>` folder on the pinned gateway (reusing an existing same-named
// project or folder owner when present), then move the session into it.
export async function createProjectAndMoveSession(
  sessionId: string,
  name: string,
  profile?: null | string
): Promise<void> {
  const label = name.trim()

  if (!label) {
    throw new Error(translateNow('sidebar.projects.moveNoFolder'))
  }

  const projectProfile = resolveProjectProfile(profile)
  const gateway = await ensureActiveGatewayOpen()

  if (!gateway) {
    throw new Error('Hermes gateway is not connected')
  }

  const moveConnectionId = activeGatewayConnectionId()
  const stillOnGateway = () => activeGateway() === gateway && activeGatewayConnectionId() === moveConnectionId

  const listed = await gateway.request<ProjectsPayload>('projects.list', { profile: projectProfile })

  const existing = (listed.projects ?? []).find(
    p => !p.archived && (labelKey(p.name) === labelKey(label) || labelKey(p.slug) === labelKey(label))
  )

  const existingPath = projectPath(existing)

  const resolved = existingPath
    ? { createdNew: false, cwd: existingPath, project: existing ?? null }
    : await createOrFindOwnerProject(gateway, label, projectProfile)

  if (stillOnGateway()) {
    if (resolved.project) {
      registerProjectOptimistically(resolved.project)
    }

    if (resolved.createdNew) {
      void refreshProjects()
    }

    if (resolved.project && projectRootCwd($projectTree.get().find(node => node.id === resolved.project?.id))) {
      await moveSessionToProject(sessionId, resolved.project.id, profile)

      return
    }
  }

  await fallbackMoveSession(gateway, sessionId, resolved.cwd, profile, stillOnGateway)
}
