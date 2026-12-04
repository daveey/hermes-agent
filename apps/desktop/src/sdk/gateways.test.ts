import { afterEach, describe, expect, it } from 'vitest'

import type { DesktopConnectionsRegistry } from '@/global'
import { resolveGateway } from '@/sdk/gateways'
import { $connectionsRegistry } from '@/store/connection-registry-state'

afterEach(() => {
  $connectionsRegistry.set(null)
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
