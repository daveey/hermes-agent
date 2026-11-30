import { createContext, useContext } from 'react'

/** Render contributions in the loaded task drawer, above its diagnostics. */
export const KANBAN_TASK_DETAILS_AREA = 'kanban.task-details'

export interface KanbanTaskDetails {
  readonly taskId: string
  /** Selected owner's board, or the drawer's selected board for legacy opens. */
  readonly board: string
  /** Desktop connection registry ID, not a producer gateway identity. Unknown for legacy opens. */
  readonly ownerGatewayId: string | undefined
  /** Exact selected owner profile; never inferred from the active connection. */
  readonly ownerProfileId: string | undefined
}

/** Host-owned scope; contributions consume it through useKanbanTaskDetails. */
export const KanbanTaskDetailsContext = createContext<KanbanTaskDetails | null>(null)

/** Null outside a loaded task drawer. Missing owner fields stay unknown. */
export function useKanbanTaskDetails(): KanbanTaskDetails | null {
  return useContext(KanbanTaskDetailsContext)
}
