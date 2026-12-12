import { isBulkPluginRead } from './ssh-request-priority'

interface SshHttpState {
  localPort: number
  remotePort: number
  ssh: { bulkBaseUrl(localPort: number, remotePort: number): Promise<string> }
}

/** Only the URL origin changes. Keep the joined path/query (including a
 * backend URL prefix), headers, token and profile binding exactly as resolved.
 * A failed bulk dial surfaces as a poll error, never falls back onto control.
 */
export async function fetchSshHttp(
  descriptor: { baseUrl: string; remoteKind?: string; token?: string; headers?: unknown; gatewayEndpoint?: unknown },
  apiPath: string,
  opts: { method?: string; body?: unknown; upload?: unknown; timeoutMs?: number; freshSocket?: boolean },
  joinedUrl: string,
  states: Iterable<SshHttpState>,
  fetchJson: (url: string, token: string | undefined, options: object) => Promise<any>
) {
  const { url, bulk } = await sshHttpRoute(descriptor, apiPath, opts.method, joinedUrl, states)

  return fetchJson(url, descriptor.token, {
    ...opts,
    bulk,
    headers: descriptor.headers,
    gatewayDescriptor: descriptor.gatewayEndpoint ? descriptor : undefined
  })
}

export async function sshHttpRoute(
  descriptor: { baseUrl: string; remoteKind?: string },
  apiPath: string,
  method: string | undefined,
  joinedUrl: string,
  states: Iterable<SshHttpState>
): Promise<{ url: string; bulk: boolean }> {
  if (descriptor.remoteKind !== 'ssh' || !isBulkPluginRead(apiPath, method)) {
    return { url: joinedUrl, bulk: false }
  }

  const origin = new URL(descriptor.baseUrl).origin
  const state = [...states].find(state => origin === `http://127.0.0.1:${state.localPort}`)

  if (!state) {
    throw new Error('SSH connection changed before plugin request.')
  }

  const bulkOrigin = await state.ssh.bulkBaseUrl(state.localPort, state.remotePort)
  const url = new URL(joinedUrl)
  const routed = new URL(bulkOrigin)
  url.host = routed.host

  return { url: url.toString(), bulk: true }
}
