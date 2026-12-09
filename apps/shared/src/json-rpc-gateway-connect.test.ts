import { describe, expect, it } from 'vitest'

import { GatewayConnectError } from './gateway-connect-error'
import { JsonRpcGatewayClient } from './json-rpc-gateway'

/** EventTarget-based WebSocket stand-in that never opens, so each failure leg can be driven by hand. */
class StuckSocket extends EventTarget {
  readyState = 0

  send(): void {}

  close(): void {
    this.readyState = 3
  }
}

const connectErrorMessage = 'Could not connect to Hermes gateway'

const rejection = (pending: Promise<void>): Promise<Error> =>
  pending.then(
    () => new Error('connect resolved'),
    (error: Error) => error
  )

const dial = (connectTimeoutMs = 1000) => {
  let socket!: StuckSocket

  const client = new JsonRpcGatewayClient({
    socketFactory: () => (socket = new StuckSocket()) as unknown as WebSocket,
    heartbeatIntervalMs: 0,
    heartbeatDeadlineMs: 0,
    connectTimeoutMs,
    connectErrorMessage
  })

  const pending = client.connect('ws://gateway.test/api/ws')
  pending.catch(() => {})

  return { client, pending, socket }
}

// Regression for #41566: the overlay showed the same sentence for an auth rejection, a TLS failure and a
// silent host, so users verified the gateway with curl and still could not tell what the app hit.
describe('JsonRpcGatewayClient.connect failure classes', () => {
  it.each([1001, 1006, 1012, 1013, 1000, 1008, 4000, 4401, 4403])('classifies a pre-open close code %s at the producer', async code => {
    const { pending, socket } = dial()
    socket.dispatchEvent(new CloseEvent('close', { code }))
    const error = await rejection(pending)
    expect(error).toBeInstanceOf(GatewayConnectError)
    expect(error).toMatchObject({ retryable: [1001, 1006, 1012, 1013].includes(code) })
  })

  it.each([400, 401, 403, 404, 429, 500, 501, 502, 503, 504])('preserves an observable HTTP %s refusal class', async status => {
    const { pending, socket } = dial()
    socket.dispatchEvent(new ErrorEvent('error', { message: `Unexpected server response: ${status}` }))
    expect(await rejection(pending)).toMatchObject({ retryable: [502, 503, 504].includes(status) })
  })

  it('a handshake close carries its code and reason, distinct from a timeout', async () => {
    const closed = dial()
    closed.socket.dispatchEvent(new CloseEvent('close', { code: 4403, reason: 'token_mismatch' }))
    const closeError = await rejection(closed.pending)

    const timedOut = dial(20)
    const timeoutError = await rejection(timedOut.pending)

    expect(closeError).toBeInstanceOf(GatewayConnectError)
    expect(closeError).toMatchObject({ retryable: false })
    expect(timeoutError).toMatchObject({ retryable: true })
    expect(closeError.message).toContain(connectErrorMessage)
    expect(closeError.message).toContain('4403')
    expect(closeError.message).toContain('token_mismatch')
    expect(timeoutError.message).toContain(connectErrorMessage)
    expect(timeoutError.message).toContain('20 ms')
    expect(timeoutError.message).not.toBe(closeError.message)
    expect(timedOut.client.connectionState).toBe('error')
  })

  it('every failure keeps the base message as its prefix — the overlay headline and includes() matchers bind to it', async () => {
    const { pending, socket } = dial()
    socket.dispatchEvent(new Event('error'))
    const error = await rejection(pending)

    expect(error.message.startsWith(connectErrorMessage)).toBe(true)
    expect(error.message).not.toBe(connectErrorMessage)
  })
})
