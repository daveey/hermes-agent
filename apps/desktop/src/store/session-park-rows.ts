import type { SessionStatusStripe } from '@/store/session-dot-state'
import type { SessionInfo } from '@/types/hermes'

export type MuteRow = Pick<SessionInfo, 'id'> &
  Partial<Pick<SessionInfo, '_lineage_root_id' | 'connection_id' | 'muted' | 'outcome' | 'profile'>>

export const parkRows = new Map<string, MuteRow>()
const priorMuteStripes = new Map<string, null | SessionStatusStripe>()
let listedRows: readonly MuteRow[] | undefined
let lineageRows: MuteRow[] | undefined

export function rememberPriorMuteStripe(id: string, stripe: null | SessionStatusStripe): void {
  priorMuteStripes.delete(id)
  priorMuteStripes.set(id, stripe)

  if (priorMuteStripes.size > 1000) {
    priorMuteStripes.delete(priorMuteStripes.keys().next().value!)
  }
}

export function priorMuteStripeForAliases(aliases: readonly string[]): null | SessionStatusStripe | undefined {
  for (const alias of aliases) {
    if (priorMuteStripes.has(alias)) {
      return priorMuteStripes.get(alias)
    }
  }

  return undefined
}

/** Preserve the array identity used by lineageAliases' index memo between renders. */
export function parkLineageRows(sessions: readonly MuteRow[]): MuteRow[] {
  if (!lineageRows || listedRows !== sessions) {
    listedRows = sessions
    lineageRows = [...parkRows.values(), ...sessions]
  }

  return lineageRows
}

export function cacheParkRow(row: MuteRow): void {
  parkRows.delete(row.id)
  parkRows.set(row.id, row)

  if (parkRows.size > 1000) {
    parkRows.delete(parkRows.keys().next().value!)
  }

  lineageRows = undefined
}

export function resetParkRowsForTests(): void {
  parkRows.clear()
  priorMuteStripes.clear()
  listedRows = undefined
  lineageRows = undefined
}
