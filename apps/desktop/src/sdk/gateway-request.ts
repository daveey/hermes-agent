import { $gateway, activeGatewayConnectionId, activeGatewayProfileKey } from '@/store/gateway'

import { type PluginGatewayRequestOptions, requestWithGatewayReconnect } from './gateway-reconnect'

/** Resolve the live socket, but never replay a pending send onto a different foreground route. */
export async function requestPluginGateway<T>(
  method: string,
  params: Record<string, unknown> = {},
  timeoutMs?: number,
  options?: PluginGatewayRequestOptions
): Promise<T> {
  if (options?.waitForReconnect && (typeof params.profile !== 'string' || !params.profile.trim())) {
    throw new Error('Reconnect requests require an explicit backend profile; use host.requestProfile for routed requests')
  }

  const connectionId = options?.waitForReconnect ? activeGatewayConnectionId() : null
  const profile = options?.waitForReconnect ? activeGatewayProfileKey() : null

  return requestWithGatewayReconnect(method, params, timeoutMs, options, (payload, timeout, signal) => {
    signal?.throwIfAborted()

    if (options?.waitForReconnect &&
        (connectionId !== activeGatewayConnectionId() || profile !== activeGatewayProfileKey())) {
      throw new Error('Hermes gateway connection changed; reopen the session')
    }

    const gateway = $gateway.get()

    if (!gateway) {
      throw new Error('Hermes gateway unavailable')
    }

    return timeout === undefined && signal === undefined
      ? gateway.request<T>(method, payload)
      : signal === undefined
        ? gateway.request<T>(method, payload, timeout)
        : gateway.request<T>(method, payload, timeout, signal)
  })
}
