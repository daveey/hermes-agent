/** Admission before HTTP/socket allocation, shared by every profile using one SSH forward.
 * Already-sent requests are never aborted/replayed. Plugin reads get at most two of six
 * slots; the rest stay available to foreground work even when background reads stall.
 */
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

  return (verb === 'GET' || verb === 'HEAD') && path.split('?')[0].startsWith('/api/plugins/')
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

    const tunnel = queue
    const background = isBulkPluginRead(path, method)

    return new Promise<T>((resolve, reject) => {
      const request: PendingRequest = {
        background,
        start: () => {
          // Promise assimilation also releases admission after a synchronous throw.
          void Promise.resolve()
            .then(send)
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
