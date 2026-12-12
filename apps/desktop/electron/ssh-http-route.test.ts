import { expect, test, vi } from 'vitest'

import { jsonAgentFor } from './api-transport'
import { fetchSshHttp, sshHttpRoute } from './ssh-http-route'

const descriptor = { baseUrl: 'http://127.0.0.1:9010/prefix', remoteKind: 'ssh' }

test('only SSH plugin reads use the bulk origin, preserving the joined profile path and query', async () => {
  const bulkBaseUrl = vi.fn(async () => 'http://127.0.0.1:9020')
  const states = [{ localPort: 9010, remotePort: 9149, ssh: { bulkBaseUrl } }]
  const url = `${descriptor.baseUrl}/api/plugins/inbox/items?profile=work&limit=100`
  const result = await sshHttpRoute(descriptor, '/api/plugins/inbox/items?profile=work', 'GET', url, states)
  expect(result).toEqual({ url: url.replace(':9010', ':9020'), bulk: true })
  expect(bulkBaseUrl).toHaveBeenCalledWith(9010, 9149)

  for (const [remoteKind, path, method] of [
    ['ssh', '/api/health', 'GET'],
    ['ssh', '/api/plugins/inbox/items', 'POST'],
    ['local', '/api/plugins/inbox/items', 'GET'],
    ['remote', '/api/plugins/inbox/items', 'GET']
  ]) {
    expect(await sshHttpRoute({ ...descriptor, remoteKind }, path, method, url, states)).toEqual({ url, bulk: false })
  }

  expect(bulkBaseUrl).toHaveBeenCalledTimes(1)
})

test('stale descriptors and failed bulk dials do not spill polling onto the control tunnel', async () => {
  const url = `${descriptor.baseUrl}/api/plugins/inbox/items`
  await expect(sshHttpRoute(descriptor, '/api/plugins/inbox/items', 'GET', url, [])).rejects.toThrow(
    'SSH connection changed'
  )
  await expect(
    sshHttpRoute(descriptor, '/api/plugins/inbox/items', 'GET', url, [
      {
        localPort: 9010,
        remotePort: 9149,
        ssh: {
          bulkBaseUrl: async () => {
            throw new Error('dial failed')
          }
        }
      }
    ])
  ).rejects.toThrow('dial failed')
})

test('HTTP dispatch preserves token, headers, body, profile query and timeout options on both lanes', async () => {
  const backend = { ...descriptor, token: 'fixture-token', headers: { 'X-Hermes-Profile': 'work' } }
  const states = [{ localPort: 9010, remotePort: 9149, ssh: { bulkBaseUrl: async () => 'http://127.0.0.1:9020' } }]
  const fetchJson = vi.fn(async () => ({ ok: true }))

  for (const method of ['GET', 'POST']) {
    const opts = { method, body: { value: 1 }, timeoutMs: 1234, freshSocket: true }
    const url = `${descriptor.baseUrl}/api/plugins/inbox/items?profile=work`
    await expect(fetchSshHttp(backend, '/api/plugins/inbox/items', opts, url, states, fetchJson)).resolves.toEqual({
      ok: true
    })
    expect(fetchJson).toHaveBeenLastCalledWith(method === 'GET' ? url.replace(':9010', ':9020') : url, backend.token, {
      ...opts,
      bulk: method === 'GET',
      headers: backend.headers,
      gatewayDescriptor: undefined
    })
  }
})

test('bulk keepalive pool is bounded and independent; fresh probes retain one-shot behavior', () => {
  for (const protocol of ['http:', 'https:']) {
    const bulk = jsonAgentFor(protocol, false, true)
    expect(bulk).not.toBe(jsonAgentFor(protocol))
    expect(bulk.maxSockets).toBe(2)
    expect(bulk).toBe(jsonAgentFor(protocol, false, true))
    const fresh = jsonAgentFor(protocol, true, true)
    expect(fresh).not.toBe(bulk)
    expect(fresh.maxSockets).toBe(1)
    fresh.destroy()
  }
})
