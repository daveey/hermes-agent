// Operator-local metrics only: never retain messages, IDs, URLs or error text.
export type RumAction = 'session_switch' | 'board_load' | 'prompt_submit' | 'cold_boot'
export type RumReason = 'http_error' | 'missing_body' | 'eof' | 'transport_error'
export type RumError = 'unhandled_rejection' | 'react_error_boundary' | 'rpc_timeout' | 'ssh_drop'
export type RumEvent =
  | { type: 'action'; action: RumAction; duration_seconds: number }
  | { type: 'sse_reconnect'; reason: RumReason }
  | { type: 'ui_error'; kind: RumError }

export function createRum(send: (events: RumEvent[]) => Promise<unknown>, now = () => performance.now()) {
  let queue: RumEvent[] = []
  let sending = false
  const enqueue = (event: RumEvent) => {
    if (queue.length < 100) queue.push(event)
  }
  return {
    action(action: RumAction, duration_seconds: number) {
      if (!['session_switch', 'board_load', 'prompt_submit', 'cold_boot'].includes(action)) return
      if (!Number.isFinite(duration_seconds) || duration_seconds < 0 || duration_seconds > 3600) return
      enqueue({ type: 'action', action, duration_seconds })
    },
    reconnect(reason: RumReason) {
      if (['http_error', 'missing_body', 'eof', 'transport_error'].includes(reason)) {
        enqueue({ type: 'sse_reconnect', reason })
      }
    },
    error(kind: RumError) {
      if (['unhandled_rejection', 'react_error_boundary', 'rpc_timeout', 'ssh_drop'].includes(kind)) {
        enqueue({ type: 'ui_error', kind })
      }
    },
    time(action: RumAction) {
      const start = now()
      let finished = false
      return () => {
        if (finished) return
        finished = true
        this.action(action, (now() - start) / 1000)
      }
    },
    async flush() {
      const events = queue
      queue = []
      if (sending || !events.length) return
      sending = true
      try {
        await send(events)
      } catch {
        // Best effort: offline and older gateways discard the batch, without retry.
      } finally {
        sending = false
      }
    }
  }
}
