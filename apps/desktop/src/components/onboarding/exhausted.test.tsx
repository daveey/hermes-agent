import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { credentialFailureMetadata } from '@/lib/provider-setup-errors'
import type * as OnboardingModule from '@/store/onboarding'
import {
  $desktopOnboarding,
  closeManualOnboarding,
  consumePendingCredentialWarning,
  requestDesktopOnboarding,
  requestDesktopOnboardingForCredentialWarning,
  startManualOnboarding,
  startManualProviderOAuth
} from '@/store/onboarding'
import { markOnboardingDecided } from '@/store/onboarding-presence'
import type * as SessionModule from '@/store/session'
import { setModelPickerOpen } from '@/store/session'

import { ExhaustedRecovery } from './exhausted'

vi.mock('@/store/onboarding', async importOriginal => ({
  ...(await importOriginal<typeof OnboardingModule>()),
  closeManualOnboarding: vi.fn(),
  startManualOnboarding: vi.fn(),
  startManualProviderOAuth: vi.fn()
}))
vi.mock('@/store/session', async importOriginal => ({
  ...(await importOriginal<typeof SessionModule>()),
  setModelPickerOpen: vi.fn()
}))

const scope = { connectionId: 'remote-owner', profile: 'research' }
const ctx = { scope, requestGateway: vi.fn(async () => undefined as never) }
const failure = { failure_kind: 'exhausted' as const, provider: 'anthropic', reset_at: 1800000000 }

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  consumePendingCredentialWarning(scope)
})

describe('exhausted recovery', () => {
  it('names the provider and real UNIX reset time and opens the existing chat model menu', () => {
    render(<ExhaustedRecovery ctx={ctx} failure={failure} />)
    expect(screen.getByRole('heading').textContent).toBe('anthropic capacity is exhausted')
    expect(screen.getByText(`Expected reset: ${new Date(failure.reset_at * 1000).toLocaleString()}`)).toBeTruthy()
    expect(screen.queryByText("Let's get you setup with Hermes Agent")).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Choose model for this chat' }))
    expect(closeManualOnboarding).toHaveBeenCalledOnce()
    expect(setModelPickerOpen).toHaveBeenCalledWith(true)
    expect(ctx.requestGateway).not.toHaveBeenCalled()
  })

  it('does not invent a reset time and keeps both account and manual provider actions owner-scoped', () => {
    render(<ExhaustedRecovery ctx={ctx} failure={{ ...failure, reset_at: null }} />)
    expect(screen.getByText('The provider has not reported a reset time.')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Add account' }))
    expect(startManualProviderOAuth).toHaveBeenCalledWith('anthropic', scope)
    fireEvent.click(screen.getByRole('button', { name: /different provider/i }))
    expect(startManualOnboarding).toHaveBeenCalledWith(null, scope)
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(closeManualOnboarding).toHaveBeenCalledOnce()
  })

  it('re-checks after the reported reset, repeats while the overlay stays up, and stops when it gives way', async () => {
    vi.useFakeTimers()

    try {
      const now = 1_800_000_000_000
      vi.setSystemTime(now)
      const reset_at = now / 1000 + 60
      const walled = { ...failure, reset_at }
      let answer: 'down' | 'ready' | 'walled' = 'walled'

      const requestGateway = vi.fn(async (method: string) => {
        if (answer === 'down') {
          throw new Error(`request timed out: ${method}`)
        }

        return (
          answer === 'ready' || method === 'setup.status'
            ? { ok: true, provider_configured: true }
            : { ok: false, ...walled }
        ) as never
      })

      const live = { scope, requestGateway }
      const rounds = () => requestGateway.mock.calls.filter(call => call[0] === 'setup.runtime_check').length
      $desktopOnboarding.set({ ...$desktopOnboarding.get(), configured: true, exhausted: walled, requested: true })
      render(<ExhaustedRecovery ctx={live} failure={walled} />)

      await vi.advanceTimersByTimeAsync(60_000)
      expect(requestGateway).not.toHaveBeenCalled()
      await vi.advanceTimersByTimeAsync(2_000)
      expect(requestGateway.mock.calls.map(call => call[0]).sort()).toEqual(['setup.runtime_check', 'setup.status'])

      // Still walled with the same reset (a backend clock behind this one): asked again, backing off.
      await vi.advanceTimersByTimeAsync(14_000)
      expect(rounds()).toBe(1)
      await vi.advanceTimersByTimeAsync(1_000)
      expect(rounds()).toBe(2)

      // A round nobody answers keeps the overlay and the install, and is asked again too.
      answer = 'down'
      await vi.advanceTimersByTimeAsync(30_000)
      expect(rounds()).toBe(3)
      expect($desktopOnboarding.get()).toMatchObject({ configured: true, requested: true, exhausted: { reset_at } })

      answer = 'ready'
      await vi.advanceTimersByTimeAsync(60_000)
      expect(rounds()).toBe(4)
      expect($desktopOnboarding.get()).toMatchObject({ configured: true, requested: false })
      expect($desktopOnboarding.get().exhausted).toBeUndefined()

      // Gone: nothing is armed after it.
      await vi.advanceTimersByTimeAsync(3_600_000)
      expect(rounds()).toBe(4)
    } finally {
      vi.useRealTimers()
    }
  })

  it('follows only the newly reported reset once a re-check adopts one', async () => {
    vi.useFakeTimers()

    try {
      const now = 1_800_000_000_000
      vi.setSystemTime(now)
      const walled = { ...failure, reset_at: now / 1000 + 60 }
      const later = { ...failure, reset_at: now / 1000 + 660 }

      const requestGateway = vi.fn(
        async (method: string) =>
          (method === 'setup.status' ? { provider_configured: true } : { ok: false, ...later }) as never
      )

      const live = { scope, requestGateway }
      const rounds = () => requestGateway.mock.calls.filter(call => call[0] === 'setup.runtime_check').length
      $desktopOnboarding.set({ ...$desktopOnboarding.get(), configured: true, exhausted: walled, requested: true })
      const view = render(<ExhaustedRecovery ctx={live} failure={walled} />)

      // The overlay re-renders with the wall the store now holds, as its parent does.
      const unsubscribe = $desktopOnboarding.listen(state => {
        if (state.exhausted) {
          view.rerender(<ExhaustedRecovery ctx={live} failure={state.exhausted} />)
        }
      })

      try {
        await vi.advanceTimersByTimeAsync(62_000)
        expect(rounds()).toBe(1)
        expect($desktopOnboarding.get().exhausted?.reset_at).toBe(later.reset_at)

        // The superseded chain's backoff (15 s, 30 s, ...) is gone; only the new reset is waited for.
        await vi.advanceTimersByTimeAsync(599_000)
        expect(rounds()).toBe(1)
        await vi.advanceTimersByTimeAsync(1_000)
        expect(rounds()).toBe(2)
      } finally {
        unsubscribe()
      }
    } finally {
      vi.useRealTimers()
    }
  })

  it('arms no re-check without a reported reset, after dismissal, or before a reset beyond the timer cap', async () => {
    vi.useFakeTimers()

    try {
      const now = 1_800_000_000_000
      vi.setSystemTime(now)
      const requestGateway = vi.fn(async (_method: string) => ({ ok: true, provider_configured: true }) as never)
      const live = { scope, requestGateway }

      const show = (reset_at: null | number) => {
        const walled = { ...failure, reset_at }
        $desktopOnboarding.set({ ...$desktopOnboarding.get(), configured: true, exhausted: walled, requested: true })

        return render(<ExhaustedRecovery ctx={live} failure={walled} />)
      }

      // A dismissed overlay takes its pending re-check with it.
      show(now / 1000 + 600).unmount()
      await vi.advanceTimersByTimeAsync(700_000)
      expect(requestGateway).not.toHaveBeenCalled()

      show(null).unmount()
      await vi.advanceTimersByTimeAsync(2_147_483_647)
      expect(requestGateway).not.toHaveBeenCalled()

      // 30 days out: the capped timer step makes no request, and the re-check still comes when due.
      const far = Date.now() / 1000 + 30 * 86_400
      show(far)
      await vi.advanceTimersByTimeAsync(2_147_483_647)
      expect(requestGateway).not.toHaveBeenCalled()
      await vi.advanceTimersByTimeAsync(30 * 86_400_000 - 2_147_483_647 + 2_000)
      expect(requestGateway).toHaveBeenCalled()
      expect($desktopOnboarding.get().requested).toBe(false)
    } finally {
      vi.useRealTimers()
    }
  })

  it('carries structured warning metadata to requested recovery instead of requiring legacy auth wording', () => {
    requestDesktopOnboardingForCredentialWarning('Quota reached', failure, scope, 'chat')
    const pending = consumePendingCredentialWarning(scope, 'chat')
    expect(pending).toEqual({ reason: 'Quota reached', failure, scope })
    // Upstream gates requested onboarding on first-run's due check having answered.
    markOnboardingDecided()
    requestDesktopOnboarding('Quota reached', failure, scope)
    expect($desktopOnboarding.get()).toMatchObject({
      exhausted: failure,
      targetScope: scope,
      requested: true,
      manual: false,
      configured: true
    })
  })

  it('does not apply a deferred warning to another connection, profile, or chat', () => {
    for (const [otherScope, session] of [
      [{ ...scope, connectionId: 'other' }, 'chat'],
      [{ ...scope, profile: 'other' }, 'chat'],
      [scope, 'other-chat']
    ] as const) {
      requestDesktopOnboardingForCredentialWarning('Quota reached', failure, scope, 'chat')
      expect(consumePendingCredentialWarning(otherScope, session)).toBeNull()
    }
  })

  it('reads exhaustion from RPC data, not prose, and preserves auth-missing and legacy contracts', () => {
    expect(credentialFailureMetadata({ data: failure })).toEqual(failure)
    expect(credentialFailureMetadata({ data: { failure_kind: 'auth_missing', provider: 'nous' } })).toEqual({
      failure_kind: 'auth_missing',
      provider: 'nous',
      reset_at: null
    })
    expect(credentialFailureMetadata(new Error('Quota reached'))).toBeUndefined()
  })
})
