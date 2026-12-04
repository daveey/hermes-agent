import { afterEach, describe, expect, it } from 'vitest'

import { createPluginContext } from '@/contrib/plugin'
import type { DesktopConnectionsRegistry } from '@/global'
import { resolveGateway, resolveHubConnectionId, resolveHubId } from '@/sdk/gateways'
import { host, resolveHubConnectionId as sdkResolveHubConnectionId, resolveHubId as sdkResolveHubId } from '@/sdk/index'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { setConnection } from '@/store/session'

afterEach(() => {
  $connectionsRegistry.set(null)
  setConnection(null)
})

describe('resolveGateway', () => {
  it('resolves by id, slug, SSH host, URL hostname, label, hub, and local from $connectionsRegistry', () => {
    $connectionsRegistry.set({
      connections: [
        { id: 'local', kind: 'local', label: 'This Mac', tokenPreview: null, tokenSet: false },
        {
          host: 'ubuntu@hermes-hub.tailnet.ts.net',
          id: 'conn-hub',
          kind: 'ssh',
          label: 'Hub (EC2)',
          tokenPreview: null,
          tokenSet: false
        },
        {
          id: 'mini-2',
          kind: 'remote',
          label: 'Mac Mini 2',
          tokenPreview: null,
          tokenSet: false,
          url: 'https://daveey-mini-2.tailnet.ts.net:8443'
        }
      ],
      primary: 'local',
      secureTokenStorage: true,
      version: 2
    } as DesktopConnectionsRegistry)

    expect(resolveGateway('mini-2')).toBe('mini-2')
    expect(resolveGateway('MINI_2')).toBe('mini-2')
    expect(resolveGateway('daveey-mini-2')).toBe('mini-2')
    expect(resolveGateway('Mac Mini 2')).toBe('mini-2')
    expect(resolveGateway('hub')).toBe('conn-hub')
    expect(resolveGateway('hermes-hub')).toBe('conn-hub')
    expect(resolveGateway('local')).toBe('local')
    expect(resolveGateway('this-device')).toBe('local')
    expect(resolveGateway('missing')).toBeNull()
    expect(resolveGateway('')).toBeNull()
  })

  it('supports explicit gateway lists with custom gateway/alias fields and fails closed on ambiguity', () => {
    const list = [
      { aliases: ['prod-hub'], gateway: 'owner', id: 'conn-1', kind: 'remote', label: 'Worker' },
      { id: 'conn-2', kind: 'remote', label: 'Worker' }
    ]

    expect(resolveGateway('owner', list)).toBe('conn-1')
    expect(resolveGateway('prod-hub', list)).toBe('conn-1')
    expect(resolveGateway('Worker', list)).toBeNull()
  })
})

describe('resolveHubId / resolveHubConnectionId', () => {
  it('prefers exact id === hermes-hub over other non-local hub matches and ignores local entries', () => {
    expect(resolveHubId(null)).toBeNull()
    expect(resolveHubId([])).toBeNull()
    expect(
      resolveHubId([
        { id: 'local', kind: 'local', label: 'hub' },
        { id: 'mac-mini', kind: 'ssh' }
      ])
    ).toBeNull()
    expect(
      resolveHubId([
        { id: 'local', mode: 'local', label: 'hub' },
        { id: 'mac-mini', kind: 'ssh' }
      ])
    ).toBeNull()
    expect(
      resolveHubId([
        { id: 'x1', kind: 'ssh', label: 'Hermes Hub' },
        { id: 'hermes-hub', kind: 'ssh' }
      ])
    ).toBe('hermes-hub')
    expect(resolveHubId(['local', 'hermes-hub'])).toBe('hermes-hub')
  })

  it('resolves a unique non-local /\\bhub\\b/i candidate across id, label, name, host and fails closed on ambiguity', () => {
    expect(resolveHubId([{ id: 'x1', kind: 'ssh', label: 'Hermes Hub' }])).toBe('x1')
    expect(resolveHubId([{ id: 'x2', kind: 'remote', host: 'ec2-hub.internal' }])).toBe('x2')
    expect(resolveHubId([{ id: 'x3', kind: 'remote', name: 'Fleet Hub' }])).toBe('x3')
    expect(
      resolveHubId([
        { id: 'hub-a', kind: 'ssh', label: 'Hub A' },
        { id: 'hub-b', kind: 'ssh', label: 'Hub B' }
      ])
    ).toBeNull()
    expect(
      resolveHubId(
        [
          { id: 'hub-a', kind: 'ssh', label: 'Hub A' },
          { id: 'hub-b', kind: 'ssh', label: 'Hub B' }
        ],
        'fallback-id'
      )
    ).toBe('fallback-id')
  })

  it('is exposed via @hermes/plugin-sdk exports, host, and ctx.gateways', () => {
    $connectionsRegistry.set({
      connections: [
        { id: 'local', kind: 'local', label: 'This Mac', tokenPreview: null, tokenSet: false },
        { id: 'hermes-hub', kind: 'ssh', label: 'Hub', tokenPreview: null, tokenSet: false }
      ],
      primary: 'local',
      secureTokenStorage: true,
      version: 2
    } as DesktopConnectionsRegistry)

    expect(resolveHubConnectionId).toBe(resolveHubId)
    expect(sdkResolveHubId()).toBe('hermes-hub')
    expect(sdkResolveHubConnectionId()).toBe('hermes-hub')
    expect(host.resolveHubId()).toBe('hermes-hub')
    expect(host.resolveHubConnectionId()).toBe('hermes-hub')

    const ctx = createPluginContext('fleet-test')
    expect(ctx.gateways.list().map(g => g.id)).toEqual(['local', 'hermes-hub'])
    expect(ctx.gateways.pickHubId()).toBe('hermes-hub')
    expect(ctx.gateways.resolveHubId([{ id: 'prod-hub', kind: 'remote' }])).toBe('prod-hub')
    expect(ctx.gateways.resolveHubConnectionId([{ id: 'local', kind: 'local' }], 'active-id')).toBe('active-id')

    $connectionsRegistry.set({
      connections: [{ id: 'local', kind: 'local', label: 'This Mac', tokenPreview: null, tokenSet: false }],
      primary: 'local',
      secureTokenStorage: true,
      version: 2
    } as DesktopConnectionsRegistry)
    setConnection({ connectionId: 'mini-2', mode: 'remote' } as never)
    expect(ctx.gateways.activeId()).toBe('mini-2')
    expect(ctx.gateways.pickHubId({ fallbackToActive: true })).toBe('mini-2')
  })
})
