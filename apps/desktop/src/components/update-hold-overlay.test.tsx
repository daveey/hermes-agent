import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { UpdateHoldOverlay } from '@/components/update-hold-overlay'
import { $desktopBoot, applyDesktopUpdateHold } from '@/store/boot'

afterEach(() => {
  cleanup()
  applyDesktopUpdateHold(null)
})

describe('UpdateHoldOverlay', () => {
  const baseHold = {
    holdId: 'hold-1',
    verdict: 'held' as const,
    ownerPid: null,
    since: Date.now() - 10_000,
    checkedAt: Date.now(),
    logPath: '/tmp/update.log'
  }

  it('shows checkout-lock copy with live PID when no update marker exists', () => {
    $desktopBoot.set({
      ...$desktopBoot.get(),
      error: null,
      updateHold: { ...baseHold, source: 'checkout', livePid: 21206 }
    })

    render(<UpdateHoldOverlay />)

    expect(screen.getByRole('heading', { name: 'Another update or build holds Hermes' })).toBeTruthy()
    expect(screen.getByTestId('update-hold-detail').textContent).toContain(
      'Process 21206 currently holds the Hermes install lock'
    )
    expect(screen.getByTestId('update-hold-detail').textContent).not.toContain('exited')

    fireEvent.click(screen.getByRole('button', { name: 'Start anyway…' }))
    expect(screen.getByRole('heading', { name: 'Start Hermes while the install lock is held?' })).toBeTruthy()
  })

  it('shows generic checkout-lock copy when no live PID is available', () => {
    $desktopBoot.set({
      ...$desktopBoot.get(),
      error: null,
      updateHold: { ...baseHold, source: 'checkout', livePid: null }
    })

    render(<UpdateHoldOverlay />)

    expect(screen.getByTestId('update-hold-detail').textContent).toContain(
      'Another process currently holds the Hermes install lock'
    )
  })

  it('keeps dead-marker copy when source is marker', () => {
    $desktopBoot.set({
      ...$desktopBoot.get(),
      error: null,
      updateHold: { ...baseHold, source: 'marker', ownerPid: 4242 }
    })

    render(<UpdateHoldOverlay />)

    expect(screen.getByRole('heading', { name: 'An earlier update still holds Hermes' })).toBeTruthy()
    expect(screen.getByTestId('update-hold-detail').textContent).toContain('The update (process 4242) exited')
  })
})
