import { GatewayConnectError, randomUuid } from '@hermes/shared'

import { TimeoutError } from '@/lib/with-timeout'

/** Opt-in replay policy shared by host.request and host.requestProfile. */
export interface PluginGatewayRequestOptions {
  /** Only enable for replay-safe methods. prompt.submit gets a stable submission_id automatically. */
  waitForReconnect?: boolean
  /** Total wall-clock budget, including RPCs and reconnect waits. Default 60 seconds. */
  retryBudgetMs?: number
  /** Stops waiting and prevents further attempts; it cannot undo an admitted RPC. */
  signal?: AbortSignal
}

const TRANSIENT_MESSAGES = new Set([
  'Hermes gateway connection closed',
  'Hermes gateway connection closed before protocol readiness',
  'Hermes gateway is not connected',
  'Hermes gateway unavailable',
  'Hermes gateway protocol readiness timed out'
])

/** Server refusals, auth failures and arbitrary timeout text are never replay authority. */
export function isPluginGatewayDisconnect(error: unknown): boolean {
  if (!(error instanceof Error) || error.name === 'AbortError' || 'code' in error || 'status' in error || 'statusCode' in error) {
    return false
  }

  if (error instanceof GatewayConnectError) {
    return error.retryable
  }

  return TRANSIENT_MESSAGES.has(error.message) || /^Backend for "[^"\n]+" is reconnecting; retry after it settles\.$/.test(error.message)
}

/** The callback must honor signal after asynchronous dialing, before sending an RPC. */
export async function requestWithGatewayReconnect<T>(
  method: string,
  params: Record<string, unknown>,
  timeoutMs: number | undefined,
  options: PluginGatewayRequestOptions | undefined,
  request: (params: Record<string, unknown>, timeoutMs?: number, signal?: AbortSignal) => Promise<T>
): Promise<T> {
  if (!options?.waitForReconnect) {
    options?.signal?.throwIfAborted()

    const signal = options?.signal

    if (!signal) {
      return request(params, timeoutMs)
    }

    let onAbort = () => {}

    const stopped = new Promise<never>((_, reject) => {
      onAbort = () => reject(signal.reason)
      signal.addEventListener('abort', onAbort, { once: true })
    })

    try {
      return await Promise.race([request(params, timeoutMs, signal), stopped])
    } finally {
      signal.removeEventListener('abort', onAbort)
    }
  }

  const budget = options.retryBudgetMs ?? 60_000

  if (!Number.isFinite(budget) || budget <= 0) {
    throw new RangeError('retryBudgetMs must be a positive finite number')
  }

  options.signal?.throwIfAborted()

  // Allocate before the first attempt: canonical-protocol otherwise mints a new identity per call.
  const payload = method === 'prompt.submit' && !params.submission_id && !params.input_id
    ? { ...params, submission_id: randomUuid() }
    : { ...params }

  const controller = new AbortController()
  const abort = () => controller.abort(options.signal?.reason)
  const timer = setTimeout(() => controller.abort(new TimeoutError('Hermes gateway reconnect timed out')), budget)
  const deadline = Date.now() + budget
  const { signal } = controller
  options.signal?.addEventListener('abort', abort, { once: true })

  const stopped = new Promise<never>((_, reject) => {
    signal.addEventListener('abort', () => reject(signal.reason), { once: true })
  })

  try {
    const attempts = async (): Promise<T> => {
      for (;;) {
        signal.throwIfAborted()
        const remaining = deadline - Date.now()

        if (remaining <= 0) {
          throw new TimeoutError('Hermes gateway reconnect timed out')
        }

        const attemptTimeout = timeoutMs === undefined || timeoutMs <= 0 ? remaining : Math.min(timeoutMs, remaining)

        try {
          return await request(payload, attemptTimeout, signal)
        } catch (error) {
          signal.throwIfAborted()

          if (!isPluginGatewayDisconnect(error)) {
            throw error
          }
        }

        // The gateway's own request gate waits for protocol readiness. Pace failed dials,
        // without an independent polling loop or a second connection owner.
        await new Promise<void>(resolve => {
          const finish = () => {
            clearTimeout(delay)
            signal.removeEventListener('abort', finish)
            resolve()
          }

          const delay = setTimeout(finish, Math.min(250, Math.max(0, deadline - Date.now())))
          signal.addEventListener('abort', finish, { once: true })
        })
      }
    }

    // A dial can be an uncancellable IPC. Bound the caller even if it never settles;
    // the passed signal fences a late dial before the real gateway sends anything.
    return await Promise.race([attempts(), stopped])
  } finally {
    clearTimeout(timer)
    options.signal?.removeEventListener('abort', abort)
  }
}
