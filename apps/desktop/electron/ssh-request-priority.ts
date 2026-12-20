/** Admission before HTTP/socket allocation, shared by every profile using one SSH forward.
 * Already-sent requests are never aborted/replayed. Plugin polls get at most two of six
 * slots; the rest stay available to foreground work even when background reads stall.
 */
import { AsyncResource } from 'node:async_hooks'

import { rpcPhaseTimer, withRpcTransport } from './rpc-phases'

interface SshRequestDescriptor {
  baseUrl: string
  remoteKind?: string
}

interface PendingRequest {
  background: boolean
  start: () => void
}

interface TunnelQueue {
  active: number
  backgroundActive: number
  foreground: PendingRequest[]
  background: PendingRequest[]
}

export function isBulkPluginRead(path: string, method?: string): boolean {
  const verb = (method || 'GET').toUpperCase()

  const url = new URL(path, 'http://backend')

  if ((verb !== 'GET' && verb !== 'HEAD') || !url.pathname.startsWith('/api/plugins/')) {
    return false
  }

  // Short plugin reads are foreground too (e.g. opening Lane Deck). Only
  // polling/refresh work belongs behind the two-slot background limit.
  return (
    url.pathname.endsWith('/live/frame') ||
    url.searchParams.has('poll') ||
    Number(url.searchParams.get('timeout')) > 0 ||
    url.searchParams.get('refresh') === '1'
  )
}

export class SshRequestPriorityGate {
  private readonly tunnels = new Map<string, TunnelQueue>()

  run<T>(
    descriptor: SshRequestDescriptor,
    path: string,
    method: string | undefined,
    send: () => Promise<T>
  ): Promise<T> {
    if (descriptor.remoteKind !== 'ssh') {
      return send()
    }

    // A re-dial gets a new loopback port. It must not inherit old stalled requests.
    const key = new URL(descriptor.baseUrl).origin
    let queue = this.tunnels.get(key)

    if (!queue) {
      queue = { active: 0, backgroundActive: 0, foreground: [], background: [] }
      this.tunnels.set(key, queue)
    }

    const sendInContext = AsyncResource.bind(() => withRpcTransport(true, send))
    const stopAdmission = rpcPhaseTimer('admission')
    const tunnel = queue
    const background = isBulkPluginRead(path, method)

    return new Promise<T>((resolve, reject) => {
      const request: PendingRequest = {
        background,
        start: () => {
          stopAdmission()
          // Promise assimilation also releases admission after a synchronous throw.
          void Promise.resolve()
            .then(sendInContext)
            .then(resolve, reject)
            .finally(() => {
              tunnel.active--

              if (background) {
                tunnel.backgroundActive--
              }

              this.drain(key, tunnel)
            })
        }
      }

      ;(background ? tunnel.background : tunnel.foreground).push(request)
      this.drain(key, tunnel)
    })
  }

  private drain(key: string, tunnel: TunnelQueue): void {
    while (tunnel.active < 6) {
      const request = tunnel.foreground.shift() || (tunnel.backgroundActive < 2 ? tunnel.background.shift() : undefined)

      if (!request) {
        break
      }

      tunnel.active++

      if (request.background) {
        tunnel.backgroundActive++
      }

      request.start()
    }

    if (tunnel.active === 0) {
      this.tunnels.delete(key)
    }
  }
}

const sshRequestPriority = new SshRequestPriorityGate()

export function withSshRequestPriority<T>(
  descriptor: SshRequestDescriptor,
  path: string,
  method: string | undefined,
  send: () => Promise<T>
): Promise<T> {
  return sshRequestPriority.run(descriptor, path, method, send)
}
