import { GatewayConnectError } from '@hermes/shared'
import { expect, it, vi } from 'vitest'

import { DialReadiness } from './dial-readiness'

it('settles an old failed dial after a synchronous state-handler redial without failing the new dial', async () => {
  const readiness = new DialReadiness(() => true)
  const first = readiness.begin(1, false)
  const waiting = readiness.wait(Number.POSITIVE_INFINITY, undefined, () => new Error('timeout'))
  readiness.trackTransport('error')
  const replacement = readiness.begin(2, false)
  const refusal = new GatewayConnectError('HTTP refusal', false)
  const opened = vi.fn()
  readiness.hold(opened).deliver('open')
  readiness.failDial(first, refusal)
  readiness.adoptReady(2, () => {})
  expect(opened).toHaveBeenCalledExactlyOnceWith('open')
  await expect(waiting).rejects.toBe(refusal)
  await expect(replacement).resolves.toBeUndefined()
  expect(readiness.ready).toBe(true)
})
