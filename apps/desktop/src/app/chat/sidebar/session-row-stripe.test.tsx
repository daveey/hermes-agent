import { act, cleanup, render } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { SessionTabAccent } from '@/app/chat/session-tab-accent'
import { resolveSessionStripe, SessionRowStatusStripe } from '@/app/chat/sidebar/session-row-stripe'
import { usePluginSessionFilters } from '@/app/chat/sidebar/use-plugin-session-filters'
import { registry } from '@/contrib/registry'
import type { DesktopConnectionsRegistry } from '@/global'
import type { SessionInfo } from '@/hermes'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $hiddenGatewayIds } from '@/store/gateway-visibility'
import { $sidebarSessionsPrePlugin, SESSION_FILTER_AREA, type SessionFilterContribution } from '@/store/session-filter'
import { $renderedSidebarSessions } from '@/store/sidebar-rendered-sessions'

function makeSession(overrides: Partial<SessionInfo> & { id: string }): SessionInfo {
  return {
    ended_at: null,
    input_tokens: 0,
    is_active: true,
    last_active: 1_700_000_000,
    message_count: 2,
    model: 'gpt-5',
    output_tokens: 0,
    preview: null,
    profile: 'default',
    source: 'cli',
    started_at: 1_700_000_000,
    title: overrides.id,
    tool_call_count: 0,
    ...overrides
  }
}

afterEach(() => {
  cleanup()
  $hiddenGatewayIds.set([])
  $connectionsRegistry.set(null)
  $sidebarSessionsPrePlugin.set([])
})

describe('resolveSessionStripe & SessionRowStatusStripe', () => {
  it('maps canonical backend outcomes, mute, and needs_you to stripes and publishes rendered state', async () => {
    const doneSession = makeSession({
      id: 'sess-done',
      outcome: {
        kind: 'done',
        status: {
          coverage: { reasons: [], state: 'complete' },
          generation: 1,
          identity: { gateway: 'hub', owner_epoch: 'e1', profile: 'default', session_id: 'sess-done' },
          kind: 'done',
          presentation: { reason_codes: [], stripe: 'done' },
          revision: 1,
          status_version: 1
        }
      }
    })

    expect(resolveSessionStripe(doneSession, true)).toEqual({ outcomePainted: true, statusStripe: 'done' })
    expect(resolveSessionStripe(doneSession, false)).toEqual({ outcomePainted: false, statusStripe: null })

    const mutedSession = makeSession({ id: 'sess-muted', muted: true })

    expect(resolveSessionStripe(mutedSession, true).statusStripe).toBe('blocked')

    const needsYouSession = makeSession({
      id: 'sess-ask',
      needs_you: [{ kind: 'decision', question: 'Ship?', ref: 'ask-1' }]
    })

    expect(resolveSessionStripe(needsYouSession, true).statusStripe).toBe('stuck')

    const { container } = render(<SessionRowStatusStripe outcomePainted session={doneSession} statusStripe="done" />)

    await act(async () => {
      await Promise.resolve()
    })

    const stripe = container.querySelector('[data-slot="session-status-stripe"]')

    expect(stripe?.getAttribute('data-status-stripe')).toBe('done')
    expect($renderedSidebarSessions.get().some(item => item.session.id === 'sess-done' && item.stripe === 'done')).toBe(
      true
    )
  })

  it('applies --pane-tab-active-accent on SessionTabAccent when stripe is present', () => {
    const stuck = makeSession({
      id: 'sess-tab',
      needs_you: [{ kind: 'decision', question: 'Ship?', ref: 'ask-1' }]
    })

    const { container } = render(
      <SessionTabAccent session={stuck} storedSessionId="sess-tab">
        <span>tab</span>
      </SessionTabAccent>
    )

    const wrapper = container.firstElementChild as HTMLElement

    expect(wrapper.getAttribute('data-session-tab-accent')).toBe('stuck')
    expect(wrapper.style.getPropertyValue('--pane-tab-active-accent')).toBe('var(--session-status-color)')
  })
})

describe('usePluginSessionFilters', () => {
  it('filters by hidden gateways and SESSION_FILTER_AREA contributions and publishes pre-plugin sessions', () => {
    $connectionsRegistry.set({
      connections: [
        { id: 'hub', kind: 'ssh', label: 'hub', tokenPreview: '', tokenSet: false },
        { id: 'mini', kind: 'ssh', label: 'mini', tokenPreview: '', tokenSet: false }
      ]
    } as DesktopConnectionsRegistry)
    $hiddenGatewayIds.set(['mini'])

    const s1 = makeSession({ connection_id: 'hub', id: 's1', kanban_active: 1 })
    const s2 = makeSession({ connection_id: 'hub', id: 's2' })
    const s3 = makeSession({ connection_id: 'mini', id: 's3', kanban_active: 1 })

    let latest: readonly SessionInfo[] = []

    function Probe({ sessions }: { sessions: SessionInfo[] }) {
      const result = usePluginSessionFilters(sessions, () => true, false)

      latest = result.visibleSessions

      return null
    }

    const filterData: SessionFilterContribution = {
      label: 'Active cards only',
      match: session => (session.kanban_active ?? 0) > 0
    }

    const unregister = registry.register({
      area: SESSION_FILTER_AREA,
      data: filterData,
      id: 'test-filter'
    })

    try {
      act(() => {
        render(<Probe sessions={[s1, s2, s3]} />)
      })

      expect(latest.map(s => s.id)).toEqual(['s1'])
      expect($sidebarSessionsPrePlugin.get().map(s => s.id)).toEqual(['s1', 's2'])
    } finally {
      unregister()
    }
  })
})
