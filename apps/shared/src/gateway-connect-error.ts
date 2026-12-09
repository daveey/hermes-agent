/** Dial failure classified at the transport, not by consumers parsing its display text. */
export class GatewayConnectError extends Error {
  readonly retryable: boolean

  constructor(message: string, retryable: boolean) {
    super(message)
    this.name = 'GatewayConnectError'
    this.retryable = retryable
  }
}

/**
 * Browser WebSocket deliberately hides HTTP handshake status. Such an opaque pre-open
 * failure is retryable within the caller's budget (no RPC has been sent). Adapters such
 * as Node's `ws` expose an ErrorEvent message; preserve known refusals as terminal.
 */
export function retryableSocketError(event: Event): boolean {
  const message = (event as ErrorEvent).message
  const status = typeof message === 'string' ? /^Unexpected server response: (\d{3})$/.exec(message) : null

  return status === null || [502, 503, 504].includes(Number(status[1]))
}
