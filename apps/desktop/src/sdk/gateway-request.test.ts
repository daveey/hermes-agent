import { JsonRpcGatewayClient } from '@hermes/shared'
import { afterEach, expect, it, vi } from 'vitest'

import { HermesGateway } from '@/api/client'
import { $gateway } from '@/store/gateway'

import { requestPluginGateway } from './gateway-request'

vi.mock('@/store/gateway', async () => {
  const { atom } = await import('nanostores')

  return {
    $gateway: atom(null),
    activeGatewayConnectionId: () => 'remote',
    activeGatewayProfileKey: () => 'worker'
  }
})

afterEach(() => {
  $gateway.set(null)
  vi.restoreAllMocks()
  vi.useRealTimers()
})

it('reuses a submission identity and explicit sibling owner across canonical gateway replacement after lost ACK', async () => {
  vi.useFakeTimers()
  vi.spyOn(JsonRpcGatewayClient.prototype, 'connect').mockResolvedValue()
  const submissions: Record<string, unknown>[] = []
  const admitted = new Set<string>()
  const first = new HermesGateway()
  const replacement = new HermesGateway()
  vi.spyOn(JsonRpcGatewayClient.prototype, 'request').mockImplementation(async (method, params = {}) => {
    if (method === 'session.resume') {
      return { session_id: 'same-id', revision: 1, execution_generation: 2, messages: [], info: {} } as never
    }

    if (method === 'prompt.submit') {
      submissions.push({ ...params })
      admitted.add(`${params.profile}:${params.submission_id}`)

      if (submissions.length === 1) {
        // Admission succeeded; only its ACK was lost. A new socket has no learned session owner.
        first.close()
        await replacement.connect('ws://localhost/api/ws?native_dial=replacement&ticket=fixture')
        $gateway.set(replacement)
        throw new Error('Hermes gateway connection closed')
      }

      return { ref: { session_id: 'same-id' }, admission_id: 'one', status: 'queued' } as never
    }

    throw new Error(`Unexpected method ${method}`)
  })

  try {
    await first.connect('ws://localhost/api/ws?native_dial=first&ticket=fixture')
    $gateway.set(first)

    const result = requestPluginGateway('prompt.submit', {
      session_id: 'same-id', profile: 'sibling', text: 'hello'
    }, undefined, { waitForReconnect: true, retryBudgetMs: 1_000 })

    await vi.advanceTimersByTimeAsync(250)
    await expect(result).resolves.toHaveProperty('submission_id')
    expect(submissions).toHaveLength(2)
    expect(submissions.map(params => params.profile)).toEqual(['sibling', 'sibling'])
    expect(submissions[0]!.submission_id).toEqual(expect.any(String))
    expect(submissions[1]!.submission_id).toBe(submissions[0]!.submission_id)
    expect(admitted.size).toBe(1)
  } finally {
    first.close()
    replacement.close()
  }
})
