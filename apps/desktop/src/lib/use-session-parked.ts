import { useEffect } from 'react'

import { $sessions } from '@/store/session'
import {
  $blockedSessionIds,
  $muteWriteGuard,
  isFreshMuteWrite,
  isSessionBlocked,
  MUTE_WRITE_GUARD_MS,
  type MuteRow,
  type MuteWrite,
  muteWriteFor,
  rememberParkRow,
  resolveSessionParked
} from '@/store/session-blocked'

import { useStoresSelector } from './use-session-slice'

/** [daveey] Fresh ⌘B write for `id` (within its guard/ack window), or `undefined`. Subscribes only to this row's write. */
export function useFreshMuteWrite(id: null | string | undefined): MuteWrite | undefined {
  return useStoresSelector([$muteWriteGuard, $sessions], () => {
    if (!id) {
      return undefined
    }

    const write = muteWriteFor(id)

    return isFreshMuteWrite(write) ? write : undefined
  })
}

/** [daveey] Whether a row is parked (⌘B): a fresh ⌘B write, else the backend's `row.muted`, else the local list.
 *  Selects this session's park boolean and write lifecycle, not unrelated rows' writes. */
export function useSessionParked(id: null | string | undefined, row: MuteRow | null | undefined): boolean {
  const write = useStoresSelector([$muteWriteGuard, $sessions], () => (id ? muteWriteFor(id) : undefined))

  useEffect(() => {
    if (!row) {
      return
    }

    rememberParkRow(row)
    const remaining = write ? write.at + MUTE_WRITE_GUARD_MS - Date.now() : 0

    // A signature-stable agreeing page may never render again. Reconcile once
    // the stale-page window closes, cancelling if the row or write changes.
    if (write?.acked && row.muted === write.value && remaining > 0) {
      const timer = setTimeout(() => rememberParkRow(row), remaining)

      return () => clearTimeout(timer)
    }
  }, [row, write])

  return useStoresSelector([$blockedSessionIds, $muteWriteGuard, $sessions], () =>
    id
      ? resolveSessionParked(
          isSessionBlocked(id, $blockedSessionIds.get(), $sessions.get()),
          row,
          muteWriteFor(id, $muteWriteGuard.get(), $sessions.get())
        )
      : false
  )
}
