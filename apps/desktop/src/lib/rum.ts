import { normalizedMethod, normalizedRoute } from './http-metric-routes'

// Operator-local metrics only: never retain messages, IDs, URLs or error text.
export type RumAction = 'session_switch' | 'board_load' | 'prompt_submit' | 'cold_boot' | 'lane_deck_load' | 'session_panel_load'
export type RumReason = 'http_error' | 'missing_body' | 'eof' | 'transport_error'
export type RumError = 'unhandled_rejection' | 'react_error_boundary' | 'rpc_timeout' | 'ssh_drop'
export type RumEvent =
  | { type: 'rpc_phase'; phase: string; duration_seconds: number }
  | { type: 'rpc'; route: string; method: string; duration_seconds: number }
  | { type: 'action'; action: RumAction; duration_seconds: number }
  | { type: 'sse_reconnect'; reason: RumReason }
  | { type: 'ui_error'; kind: RumError }

export function createRum(send: (events: RumEvent[]) => Promise<unknown>, now = () => performance.now()) {
  let queue: RumEvent[] = []
  let phases: RumEvent[] = []
  let sending = false
  let sendingDiagnostics = false

  const enqueue = (event: RumEvent) => {
    if (queue.length < 100) {queue.push(event)}
  }

  return {
    action(action: RumAction, duration_seconds: number) {
      if (!['session_switch', 'board_load', 'prompt_submit', 'cold_boot', 'lane_deck_load', 'session_panel_load'].includes(action)) {return}

      if (!Number.isFinite(duration_seconds) || duration_seconds < 0 || duration_seconds > 3600) {return}
      enqueue({ type: 'action', action, duration_seconds })
    },
    phase(phase: string, duration_seconds: number) {
      if (!['admission', 'ssh_transport', 'http_transport', 'response_decode', 'ipc_roundtrip'].includes(phase)) {return}

      if (!Number.isFinite(duration_seconds) || duration_seconds < 0 || duration_seconds > 3600) {return}

      if (phases.length < 100) {phases.push({ type: 'rpc_phase', phase, duration_seconds })}
    },
    rpc(path: string, method: string, duration_seconds: number) {
      const route = normalizedRoute(path)

      if (!route || !Number.isFinite(duration_seconds) || duration_seconds < 0 || duration_seconds > 3600) {return}
      enqueue({ type: 'rpc', route, method: normalizedMethod(method), duration_seconds })

      if (route === '/api/plugins/throughput/{route}') {this.phase('ipc_roundtrip', duration_seconds)}
    },
    async http<T>(path: string, method: string, run: () => Promise<T>): Promise<T> {
      const start = now()

      try {
        return await run()
      } finally {
        this.rpc(path, method, (now() - start) / 1000)
      }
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
        if (finished) {return}
        finished = true
        this.action(action, (now() - start) / 1000)
      }
    },
    async request<T>(method: string, run: () => Promise<T>): Promise<T> {
      const finish = method === 'prompt.submit' ? this.time('prompt_submit') : undefined

      try {
        return await run()
      } catch (error) {
        // Match the RPC channel's timeout, never forward arbitrary error text.
        if (error instanceof Error && /^(request timed out after \d+s:|Hermes gateway request timed out$)/.test(error.message)) {
          this.error('rpc_timeout')
        }

        throw error
      } finally {
        finish?.()
      }
    },
    async flush() {
      const events = queue
      queue = []
      const diagnostics = phases
      phases = []

      if (sending || (!events.length && !diagnostics.length)) {return}
      sending = true

      try {
        if (events.length) {await send(events)}
      } catch {
        // Best effort: preserve established delivery even on older backends.
      } finally {
        sending = false
      }

      // Diagnostic delivery must never hold the primary sample delivery lock.
      if (sendingDiagnostics || !diagnostics.length) {return}
      sendingDiagnostics = true

      try {
        // Separate batches: an older runtime rejecting new phases must not
        // discard the existing RPC/action samples used by alerts.
        await send(diagnostics)
      } catch {
        // Best effort: offline and older gateways discard the batch, without retry.
      } finally {
        sendingDiagnostics = false
      }
    }
  }
}

// Low-level clients import this module, never desktop-rum (which imports the
// API client). The composition root supplies delivery without an import cycle.
let sender: (events: RumEvent[]) => Promise<unknown> = async () => {}
export const desktopRum = createRum(events => sender(events))

export function setRumSender(send: typeof sender) {
  sender = send
}

let ready = false

export function noteDesktopReady() {
  if (ready) {return}
  ready = true
  // Navigation-relative, not hook-mount-relative; reconnects never reset it.
  desktopRum.action('cold_boot', performance.now() / 1000)
}
