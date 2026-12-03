import type { SessionInfo } from '@/hermes'

type SessionKanbanFields = SessionInfo & {
  kanban_active?: number | null
  kanban_blocked?: number | null
  kanban_held?: number | null
  kanban_parked?: number | null
  kanban_stalled?: number | null
  needs_you?: readonly unknown[] | null
}

/** True for synthetic backend kanban-owner sessions (`kanban_owner_*`). */
export function isKanbanOwnerSession(row: SessionInfo): boolean {
  return row.id.startsWith('kanban_owner_') || row._lineage_root_id?.startsWith('kanban_owner_') === true
}

/** True when a session currently carries live open/blocked/held/parked kanban work. */
export function sessionHasOpenCards(row: SessionInfo): boolean {
  const s = row as SessionKanbanFields

  return (
    (s.kanban_active ?? 0) > 0 ||
    (s.kanban_blocked ?? 0) > 0 ||
    (s.kanban_held ?? 0) > 0 ||
    (s.kanban_parked ?? 0) > 0 ||
    (s.kanban_stalled ?? 0) > 0 ||
    (s.needs_you?.length ?? 0) > 0
  )
}

function sessionActivityAt(row: SessionInfo): number {
  return Number(row.last_active ?? row.started_at ?? 0) || 0
}

function partition(rows: SessionInfo[]) {
  return {
    background: rows
      .filter(row => isKanbanOwnerSession(row) && sessionHasOpenCards(row))
      .sort((a, b) => sessionActivityAt(b) - sessionActivityAt(a)),
    pinned: rows.filter(row => !isKanbanOwnerSession(row))
  }
}

function outsideOrdinaryLists(row: SessionInfo, isPinned: (row: SessionInfo) => boolean) {
  return isKanbanOwnerSession(row) || isPinned(row)
}

function hiddenFromProjects(
  row: SessionInfo,
  isPinned: (row: SessionInfo) => boolean,
  filtersNarrow: boolean,
  matchesFilters: (row: SessionInfo) => boolean
) {
  return outsideOrdinaryLists(row, isPinned) || (filtersNarrow && !matchesFilters(row))
}

export const ownerChatPolicy = { hiddenFromProjects, outsideOrdinaryLists, partition }
