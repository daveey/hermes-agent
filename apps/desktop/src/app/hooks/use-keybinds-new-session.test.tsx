// @vitest-environment jsdom
import { renderHook } from '@testing-library/react'
import type { ReactNode } from 'react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { isMacPlatform } from '@/lib/platform'
import { $defaultProfileRoute } from '@/store/default-profile'
import { resetBinding } from '@/store/keybinds'
import { $newChatProfile, $newChatRoute, ensureGatewayAgent } from '@/store/profile'

import { useKeybinds } from './use-keybinds'

vi.mock('@/store/profile', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  ensureGatewayAgent: vi.fn(async () => undefined)
}))

vi.mock('@/themes/context', () => ({
  useTheme: () => ({ resolvedMode: 'light', setMode: vi.fn() })
}))

const deps = {
  archiveSelectedSession: vi.fn(),
  openNewSessionTab: vi.fn(),
  requestGateway: vi.fn(),
  startFreshSession: vi.fn(),
  toggleCommandCenter: vi.fn(),
  toggleSelectedPin: vi.fn()
}

function pressN(shiftKey: boolean): KeyboardEvent {
  const event = new KeyboardEvent('keydown', {
    bubbles: true,
    cancelable: true,
    code: 'KeyN',
    ctrlKey: !isMacPlatform(),
    key: shiftKey ? 'N' : 'n',
    metaKey: isMacPlatform(),
    shiftKey
  })

  window.document.body.dispatchEvent(event)

  return event
}

describe('⌘N / ⌘⇧N new session gateway targeting', () => {
  let unmount: (() => void) | undefined

  beforeEach(() => {
    unmount = renderHook(() => useKeybinds(deps), {
      wrapper: ({ children }: { children: ReactNode }) => <MemoryRouter>{children}</MemoryRouter>
    }).unmount
  })

  afterEach(() => {
    unmount?.()
    unmount = undefined
    resetBinding('session.new')
    resetBinding('session.newSameGateway')
    deps.startFreshSession.mockReset()
    $defaultProfileRoute.set(null)
    $newChatProfile.set(null)
    $newChatRoute.set(null)
    vi.mocked(ensureGatewayAgent).mockClear()
    window.history.replaceState(null, '', '/')
  })

  it('ordinary peer same-gateway creation (⌘⇧N) does not re-home to its boot seed', () => {
    window.history.replaceState(null, '', '/?peer=1&profile=default&connectionId=boot-owner')
    pressN(true)

    expect(deps.startFreshSession).toHaveBeenCalledOnce()
    expect(ensureGatewayAgent).not.toHaveBeenCalled()
    expect($newChatRoute.get()).toBeNull()
  })

  it('explicit profile-window creation (⌘N) returns to its boot owner rather than saved default', () => {
    window.history.replaceState(null, '', '/?peer=1&profileWindow=1&profile=ai-dev&connectionId=boot-owner')
    $defaultProfileRoute.set({ connectionId: 'saved-elsewhere', profile: 'default' })
    pressN(false)

    expect(deps.startFreshSession).toHaveBeenCalledOnce()
    expect($newChatRoute.get()).toEqual({ connectionId: 'boot-owner', profile: 'ai-dev' })
    expect(ensureGatewayAgent).toHaveBeenCalledWith('boot-owner', 'ai-dev')
  })

  it('⌘N starts the new session on the saved new-session gateway', () => {
    $defaultProfileRoute.set({ connectionId: 'hermes-hub', profile: 'default' })

    const event = pressN(false)

    expect(event.defaultPrevented).toBe(true)
    expect(deps.startFreshSession).toHaveBeenCalledOnce()
    expect($newChatRoute.get()).toEqual({ connectionId: 'hermes-hub', profile: 'default' })
    expect(ensureGatewayAgent).toHaveBeenCalledWith('hermes-hub', 'default')
  })

  it('⌘⇧N stays on the current gateway even when a new-session gateway is saved', () => {
    $defaultProfileRoute.set({ connectionId: 'hermes-hub', profile: 'default' })

    pressN(true)

    expect(deps.startFreshSession).toHaveBeenCalledOnce()
    expect($newChatRoute.get()).toBeNull()
    expect(ensureGatewayAgent).not.toHaveBeenCalled()
  })
})
