/**
 * Narrow the persisted sidebar project filter to ids the ACTIVE tree resolves.
 * The filter's storage is shared across profiles and outlives project
 * deletes/rebuilds, so ids that resolve nowhere must be inert, not fatal
 * (#96246, #97762). Fail-open while the tree is still loading.
 */
export function resolveLiveProjectFilter(
  projectFilter: readonly string[],
  tree: readonly { id: string }[] | null | undefined
): readonly string[] {
  if (!projectFilter.length) {
    return projectFilter
  }

  if (!tree || !tree.length) {
    return []
  }

  const liveIds = new Set(tree.map(project => project.id))

  return projectFilter.filter(id => liveIds.has(id))
}

/**
 * Drop EVERY project with no sessions (explicit ones too), keeping Home and
 * `keepId` (the active/entered project) so opening an empty project doesn't
 * bounce the sidebar back to the overview.
 */
export function filterToNonEmptyProjects<T extends { id: string; isNoProject?: boolean; sessionCount?: number }>(
  projects: readonly T[],
  keepId?: null | string
): T[] {
  return projects.filter(project => project.isNoProject || project.id === keepId || (project.sessionCount ?? 0) > 0)
}

/** The sidebar overview projects after applying the Show empty projects preference. */
export function sidebarProjectsShown<
  T extends { id: string; isAuto?: boolean; isNoProject?: boolean; sessionCount?: number }
>(projects: readonly T[], keepId?: null | string, showEmpty = false): T[] {
  return showEmpty ? [...projects] : filterToNonEmptyProjects(projects, keepId)
}

/**
 * The sidebar overview is a session history, not a disk browser (#53004): an
 * auto-promoted repo with no sessions yet stays out of the sidebar until work
 * lands there (it reappears the moment it owns a session). Explicit projects
 * and the Home bucket always render — the user created or kept those. Session
 * counts come from the backend `projects.tree`, so this stays live without
 * client-side re-derivation.
 */
export function filterToSessionBearingProjects<
  T extends { isAuto?: boolean; isNoProject?: boolean; sessionCount?: number }
>(projects: readonly T[]): T[] {
  return projects.filter(project => !project.isAuto || project.isNoProject || (project.sessionCount ?? 0) > 0)
}
