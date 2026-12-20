import { setImmediate } from 'node:timers'

import { expect, test } from 'vitest'

import { rpcTransportTimer, withRpcPhases } from './rpc-phases'
import { isBulkPluginRead, SshRequestPriorityGate } from './ssh-request-priority'

test('queued diagnostics retain the waiting request context when another request drains it', async () => {
  const gate = new SshRequestPriorityGate()
  let now = 0
  const phases: Array<[string, number]> = []
  const releases: Array<() => void> = []

  const blockers = Array.from({ length: 6 }, () => gate.run(
    { baseUrl: 'http://127.0.0.1:9000', remoteKind: 'ssh' }, '/api/status', 'GET',
    () => new Promise<void>(resolve => releases.push(resolve))
  ))

  await tick()

  const pending = withRpcPhases((phase, seconds) => phases.push([phase, seconds]), () => gate.run(
    { baseUrl: 'http://127.0.0.1:9000', remoteKind: 'ssh' }, '/api/plugins/throughput/kanban', 'GET',
    async () => {
      const stop = rpcTransportTimer()
      now += 25
      stop()

      return 'decoded'
    }
  ), () => now)

  expect(phases).toEqual([])
  now = 500
  releases[0]()
  expect(await pending).toBe('decoded')
  expect(phases).toEqual([['admission', 0.5], ['ssh_transport', 0.025]])
  releases.slice(1).forEach(release => release())
  await Promise.all(blockers)
})

const ssh = { baseUrl: 'http://127.0.0.1:9000', remoteKind: 'ssh' }
const tick = () => new Promise<void>(resolve => setImmediate(resolve))

function heldRequests(gate: SshRequestPriorityGate) {
  const dispatched: string[] = []
  const releases: (() => void)[] = []
  const promises: Promise<string>[] = []
  let active = 0
  let peak = 0

  const request = (path: string, descriptor = ssh, method?: string) => {
    const result = gate.run(descriptor, path, method, () => {
      dispatched.push(path)
      active++
      peak = Math.max(peak, active)

      return new Promise<string>(resolve =>
        releases.push(() => {
          active--
          resolve(path)
        })
      )
    })

    promises.push(result)

    return result
  }

  const finish = async () => {
    // Drain every queued request, not just the first admitted wave.
    while (releases.length) {
      releases.splice(0).forEach(release => release())
      await tick()
    }

    await Promise.all(promises)
  }

  return { dispatched, finish, peak: () => peak, releases, request }
}

test('long polls and refreshes cannot hold short interactive plugin reads behind the bulk queue', async () => {
  const requests = heldRequests(new SshRequestPriorityGate())

  const polls = [
    '/api/plugins/browser-focus/live/frame?timeout=1.5',
    '/api/plugins/inbox/loops?refresh=1',
    '/api/plugins/inbox/loops?refresh=1&profile=work'
  ]

  polls.forEach(path => requests.request(path))
  await tick()
  expect(requests.dispatched).toEqual(polls.slice(0, 2))

  const interactive = '/api/plugins/lane-deck/view?lane=craftmax'
  requests.request(interactive)
  await tick()
  expect(requests.dispatched).toEqual([...polls.slice(0, 2), interactive])
  await requests.finish()
  expect(requests.dispatched).toHaveLength(4)
})

test('background classification preserves methods and excludes ordinary plugin reads', () => {
  expect(isBulkPluginRead('/api/plugins/browser-focus/live/frame')).toBe(true)
  expect(isBulkPluginRead('/api/plugins/events/changes?timeout=1.5', 'head')).toBe(true)
  expect(isBulkPluginRead('/api/plugins/inbox/loops?refresh=1', 'POST')).toBe(false)
  expect(isBulkPluginRead('/api/sessions?poll=1')).toBe(false)
  expect(isBulkPluginRead('/api/plugins/lane-deck/view?refresh=0')).toBe(false)
})

test('a reconnect poll burst reserves capacity for session reads and remains bounded until drained', async () => {
  const requests = heldRequests(new SshRequestPriorityGate())

  for (let index = 0; index < 20; index++) {
    requests.request(`/api/plugins/session-panel/changes?poll=${index}`)
  }

  await tick()
  expect(requests.dispatched).toHaveLength(2)

  const interactive = ['/api/sessions/one/messages', '/api/sessions/two/timeline?cursor=3', '/api/profiles?profile=all']
  interactive.forEach(path => requests.request(path))
  await tick()
  expect(requests.dispatched.slice(2)).toEqual(interactive)
  expect(requests.dispatched).toHaveLength(5)

  await requests.finish()
  expect(requests.dispatched).toHaveLength(23)
  expect(requests.peak()).toBeLessThanOrEqual(6)
})

test('foreground reads and plugin writes overtake queued polls whenever a saturated tunnel releases a slot', async () => {
  const requests = heldRequests(new SshRequestPriorityGate())

  for (let index = 0; index < 4; index++) {
    requests.request(`/api/sessions/active-${index}/timeline`)
  }

  for (let index = 0; index < 20; index++) {
    requests.request(`/api/plugins/inbox/items?poll=${index}`)
  }

  await tick()
  expect(requests.dispatched).toHaveLength(6)

  const interactive = [
    '/api/sessions/new/messages',
    '/api/sessions/new/timeline',
    '/api/profiles',
    '/api/plugins/inbox/ack'
  ]

  interactive.forEach(path => requests.request(path, ssh, path.endsWith('/ack') ? 'POST' : 'GET'))
  await tick()
  expect(requests.dispatched).toHaveLength(6)

  for (const [index, path] of interactive.entries()) {
    // First free a background slot: both queues are eligible, so priority (not
    // just the background concurrency cap) must select the interactive read.
    requests.releases.splice(index === 0 ? 4 : 0, 1)[0]()
    await tick()
    expect(requests.dispatched.at(-1)).toBe(path)
  }

  await requests.finish()
  expect(requests.dispatched).toHaveLength(28)
  expect(requests.peak()).toBe(6)
})

test('tunnels are independent, profiles share a tunnel, and local/direct-URL requests bypass the gate', async () => {
  const requests = heldRequests(new SshRequestPriorityGate())

  for (let index = 0; index < 5; index++) {
    requests.request(`/api/plugins/inbox/items?poll=1&profile=p${index}`)
  }

  requests.request('/api/profiles', { ...ssh, baseUrl: 'http://127.0.0.1:9001' })

  for (const remoteKind of ['url', 'local']) {
    for (let index = 0; index < 8; index++) {
      requests.request(`/api/plugins/inbox/items?poll=${index}`, { ...ssh, remoteKind })
    }
  }

  await tick()
  expect(requests.dispatched).toHaveLength(19)
  await requests.finish()
  expect(requests.dispatched).toHaveLength(22)
})

test('failed sends release both limits without replaying and a subsequent burst is bounded again', async () => {
  const gate = new SshRequestPriorityGate()
  let calls = 0

  const failed = [0, 1, 2, 3].map(index =>
    gate.run(ssh, '/api/plugins/inbox/items?poll=1', 'HEAD', () => {
      calls++

      if (index % 2 === 0) {
        throw new Error('synchronous failure')
      }

      return Promise.reject(new Error('transport failure'))
    })
  )

  const results = await Promise.allSettled(failed)
  await tick()
  expect(results.map(result => result.status)).toEqual(Array(4).fill('rejected'))
  expect(calls).toBe(4)

  const requests = heldRequests(gate)

  for (let index = 0; index < 20; index++) {
    requests.request('/api/plugins/kanban/board?poll=1')
  }

  await tick()
  expect(requests.dispatched).toHaveLength(2)
  await requests.finish()
  expect(requests.dispatched).toHaveLength(20)
})
