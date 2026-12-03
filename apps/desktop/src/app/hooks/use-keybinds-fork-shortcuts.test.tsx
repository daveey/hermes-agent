// @vitest-environment jsdom
import { renderHook } from '@testing-library/react'
import type { ReactNode } from 'react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type * as ComposerFocus from '@/app/chat/composer/focus'
import { isMacPlatform } from '@/lib/platform'
import { $commandPaletteOpen, $commandPalettePage, $moveToProjectTarget } from '@/store/command-palette'
import type * as ReloadAll from '@/store/reload-all'
import { $selectedStoredSessionId, $sessions } from '@/store/session'
import { $sessionRenameTarget } from '@/store/session-rename'
import { makeSessionInfo } from '@/test/session-info'

import { useKeybinds } from './use-keybinds'

const mocks = vi.hoisted(() => ({
  reloadAppAndBackend: vi.fn(),
  requestComposerSubmit: vi.fn(() => true)
}))

vi.mock('@/app/chat/composer/focus', async importOriginal => ({
  ...(await importOriginal<typeof ComposerFocus>()),
  requestComposerSubmit: mocks.requestComposerSubmit
}))

vi.mock('@/store/reload-all', async importOriginal => ({
  ...(await importOriginal<typeof ReloadAll>()),
  reloadAppAndBackend: mocks.reloadAppAndBackend
}))

vi.mock('@/themes/context', () => ({
  useTheme: () => ({ resolvedMode: 'light', setMode: vi.fn() })
}))

function press(key: string, code: string, options: { shiftKey?: boolean } = {}): KeyboardEvent {
  const event = new KeyboardEvent('keydown', {
    bubbles: true,
    cancelable: true,
    code,
    ctrlKey: !isMacPlatform(),
    key,
    metaKey: isMacPlatform(),
    shiftKey: options.shiftKey ?? false
  })

  window.document.body.dispatchEvent(event)

  return event
}

describe('fork keyboard shortcuts (⌘R, ⇧⌘R, ⌘⇧E, ⌘⇧P, ⌘⇧N)', () => {
  const deps = {
    archiveSelectedSession: vi.fn(),
    openNewSessionTab: vi.fn(),
    requestGateway: vi.fn(),
    startFreshSession: vi.fn(),
    toggleCommandCenter: vi.fn(),
    toggleSelectedPin: vi.fn()
  }

  let unmount: (() => void) | undefined

  beforeEach(() => {
    $sessions.set([makeSessionInfo({ id: 's1', profile: 'coder', title: 'Alpha' })])
    $selectedStoredSessionId.set('s1')
    unmount = renderHook(() => useKeybinds(deps), {
      wrapper: ({ children }: { children: ReactNode }) => <MemoryRouter>{children}</MemoryRouter>
    }).unmount
  })

  afterEach(() => {
    unmount?.()
    $sessions.set([])
    $selectedStoredSessionId.set(null)
    $sessionRenameTarget.set(null)
    $commandPaletteOpen.set(false)
    $commandPalettePage.set(null)
    $moveToProjectTarget.set(null)
    deps.startFreshSession.mockReset()
    mocks.reloadAppAndBackend.mockReset()
    mocks.requestComposerSubmit.mockReset()
  })

  it('⌘R submits "resume" to the active composer', () => {
    const event = press('r', 'KeyR')

    expect(event.defaultPrevented).toBe(true)
    expect(mocks.requestComposerSubmit).toHaveBeenCalledWith('resume', { target: 'active' })
  })

  it('⇧⌘R restarts backend and reloads window', () => {
    const event = press('R', 'KeyR', { shiftKey: true })

    expect(event.defaultPrevented).toBe(true)
    expect(mocks.reloadAppAndBackend).toHaveBeenCalledOnce()
  })

  it('⌘⇧E opens the global session rename dialog for the selected session', () => {
    const event = press('E', 'KeyE', { shiftKey: true })

    expect(event.defaultPrevented).toBe(true)
    expect($sessionRenameTarget.get()).toEqual({ profile: 'coder', sessionId: 's1' })
  })

  it('⌘⇧P opens the move-to-project command palette page for the selected session', () => {
    const event = press('P', 'KeyP', { shiftKey: true })

    expect(event.defaultPrevented).toBe(true)
    expect($moveToProjectTarget.get()).toEqual({ profile: 'coder', sessionId: 's1' })
    expect($commandPalettePage.get()).toBe('move-to-project')
    expect($commandPaletteOpen.get()).toBe(true)
  })

  it('⌘⇧N starts a fresh session on the current gateway', () => {
    const event = press('N', 'KeyN', { shiftKey: true })

    expect(event.defaultPrevented).toBe(true)
    expect(deps.startFreshSession).toHaveBeenCalledOnce()
  })
})
