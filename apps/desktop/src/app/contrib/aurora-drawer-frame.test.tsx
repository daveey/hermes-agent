import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import {
  $auroraDrawerCollapsed,
  $auroraDrawerWidth,
  AURORA_DRAWER_DEFAULT_WIDTH,
  AURORA_DRAWER_MAX_WIDTH,
  AURORA_DRAWER_MIN_WIDTH,
  AuroraDrawerFrame
} from './aurora-drawer-frame'

const mount = () =>
  render(
    <AuroraDrawerFrame>
      <span>Board body</span>
    </AuroraDrawerFrame>
  )

const aside = () => screen.getByRole('complementary', { name: 'Aurora' })
const sash = () => screen.getByRole('separator', { name: 'Resize Kanban panel' })

beforeEach(() => {
  $auroraDrawerCollapsed.set(false)
  $auroraDrawerWidth.set(AURORA_DRAWER_DEFAULT_WIDTH)
})

afterEach(cleanup)

describe('Aurora drawer frame', () => {
  it('minimizes to a strip without the board and restores it, persisting the choice', () => {
    mount()
    expect(screen.getByText('Board body')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Minimize Kanban panel' }))
    expect(screen.queryByText('Board body')).toBeNull()
    expect(aside().hasAttribute('data-collapsed')).toBe(true)
    expect(localStorage.getItem('hermes.desktop.auroraDrawer.collapsed')).toBe('true')
    fireEvent.click(screen.getByRole('button', { name: 'Expand Kanban panel' }))
    expect(screen.getByText('Board body')).toBeTruthy()
    expect(aside().hasAttribute('data-collapsed')).toBe(false)
    expect(localStorage.getItem('hermes.desktop.auroraDrawer.collapsed')).toBe('false')
  })

  it('drags the left edge to resize: left widens, right narrows, clamped at both ends', () => {
    mount()
    expect(aside().style.width).toBe(`${AURORA_DRAWER_DEFAULT_WIDTH}px`)
    fireEvent.pointerDown(sash(), { button: 0, clientX: 1000 })
    act(() => {
      window.dispatchEvent(new MouseEvent('pointermove', { clientX: 900 }))
    })
    expect(aside().style.width).toBe(`${AURORA_DRAWER_DEFAULT_WIDTH + 100}px`)
    expect(localStorage.getItem('hermes.desktop.auroraDrawer.width')).toBe(String(AURORA_DRAWER_DEFAULT_WIDTH + 100))
    act(() => {
      window.dispatchEvent(new MouseEvent('pointermove', { clientX: -5000 }))
    })
    expect(aside().style.width).toBe(`${AURORA_DRAWER_MAX_WIDTH}px`)
    act(() => {
      window.dispatchEvent(new MouseEvent('pointermove', { clientX: 5000 }))
    })
    expect(aside().style.width).toBe(`${AURORA_DRAWER_MIN_WIDTH}px`)
    act(() => {
      window.dispatchEvent(new MouseEvent('pointerup'))
      window.dispatchEvent(new MouseEvent('pointermove', { clientX: 900 }))
    })
    // Released: further moves no longer resize.
    expect(aside().style.width).toBe(`${AURORA_DRAWER_MIN_WIDTH}px`)
  })

  it('ignores non-primary buttons, resizes from the keyboard and resets on double-click', () => {
    mount()
    fireEvent.pointerDown(sash(), { button: 2, clientX: 1000 })
    act(() => {
      window.dispatchEvent(new MouseEvent('pointermove', { clientX: 800 }))
    })
    expect(aside().style.width).toBe(`${AURORA_DRAWER_DEFAULT_WIDTH}px`)
    fireEvent.keyDown(sash(), { key: 'ArrowLeft' })
    expect(sash().getAttribute('aria-valuenow')).toBe(String(AURORA_DRAWER_DEFAULT_WIDTH + 16))
    fireEvent.keyDown(sash(), { key: 'ArrowRight' })
    fireEvent.keyDown(sash(), { key: 'ArrowRight' })
    expect(aside().style.width).toBe(`${AURORA_DRAWER_DEFAULT_WIDTH - 16}px`)
    fireEvent.doubleClick(sash())
    expect(aside().style.width).toBe(`${AURORA_DRAWER_DEFAULT_WIDTH}px`)
    // The default width is stored as "no override", so a later default change applies.
    expect(localStorage.getItem('hermes.desktop.auroraDrawer.width')).toBeNull()
  })
})
