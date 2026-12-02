import { useCallback, useEffect, useRef, useState } from 'react'

import {
  applyStateEvent,
  type AuroraClientOptions,
  type AuroraState,
  EMPTY_STATE,
  fetchAuroraState,
  postAuroraAction,
  subscribeAuroraState
} from '@/lib/aurora-state'

export interface UseAuroraState {
  state: AuroraState
  error: string | null
  pending: string | null
  act: (action: string, cardId: string, note?: string) => Promise<void>
}

// Live Aurora drawer state: one snapshot fetch, then `/v1/state/stream` SSE deltas. `act` posts to
// /v1/state/actions and adopts the returned state (or refetches when none comes back).
export function useAuroraState(opts: AuroraClientOptions | null, sessionId?: string): UseAuroraState {
  const [state, setState] = useState<AuroraState>(EMPTY_STATE)
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState<string | null>(null)
  const optsRef = useRef(opts)
  optsRef.current = opts
  const baseUrl = opts?.baseUrl ?? ''
  const token = opts?.token ?? null

  useEffect(() => {
    if (!baseUrl) {
      return
    }

    const o = { ...optsRef.current, baseUrl, token }
    let live = true
    fetchAuroraState(o, sessionId)
      .then(s => live && setState(prev => (s.version >= prev.version ? s : prev)))
      .catch(e => live && setError(String(e?.message ?? e)))

    const stop = subscribeAuroraState(
      o,
      (event, data) => live && setState(prev => applyStateEvent(prev, event, data)),
      sessionId
    )

    return () => {
      live = false
      stop()
    }
  }, [baseUrl, token, sessionId])

  const act = useCallback(
    async (action: string, cardId: string, note?: string) => {
      const o = optsRef.current

      if (!o?.baseUrl) {
        return
      }

      setPending(`${action}:${cardId}`)
      setError(null)

      try {
        const next = (await postAuroraAction(o, action, cardId, note)) ?? (await fetchAuroraState(o, sessionId))
        setState(prev => (next.version >= prev.version ? next : prev))
      } catch (e) {
        setError(String((e as Error)?.message ?? e))
      } finally {
        setPending(null)
      }
    },
    [sessionId]
  )

  return { state, error, pending, act }
}
