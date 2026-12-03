import { cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { HermesConnection } from '@/global'
import { $connection } from '@/store/session'
import { stubResizeObserver } from '@/test/jsdom'

import { usePanelTitlebar } from './panel-titlebar'

function rect(left: number, width: number): DOMRect {
  return { bottom: 34, height: 34, left, right: left + width, top: 0, width, x: left, y: 0 } as DOMRect
}

beforeEach(() => {
  stubResizeObserver()

  const left = globalThis.document.createElement('div')
  left.dataset.titlebarCluster = 'left'
  left.getBoundingClientRect = () => rect(100, 60)

  const right = globalThis.document.createElement('div')
  right.dataset.titlebarCluster = 'right'
  right.getBoundingClientRect = () => rect(900, 80)

  globalThis.document.body.append(left, right)
  $connection.set({ isFullscreen: false, windowButtonPosition: { x: 20, y: 10 } } as unknown as HermesConnection)
  vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
    cb(0)

    return 0
  })
  vi.stubGlobal('cancelAnimationFrame', () => undefined)
})

afterEach(() => {
  cleanup()
  globalThis.document.body.innerHTML = ''
  vi.unstubAllGlobals()
  $connection.set(null)
})

describe('usePanelTitlebar contributed titlebar tools reservation [daveey]', () => {
  it('reserves the contributed pane-tools cluster too, so the window-drag handle never covers its buttons', () => {
    // Plugin titlebar tools (titleBar.tools.right) render in their own cluster
    // left of the fixed one. Electron app-region ignores stacking, so a drag
    // handle under them turns every real click into a window drag.
    const tools = globalThis.document.createElement('div')
    tools.dataset.titlebarCluster = 'tools'
    tools.getBoundingClientRect = () => rect(500, 384)
    globalThis.document.body.append(tools)

    const element = globalThis.document.createElement('div')
    element.getBoundingClientRect = () => rect(0, 1000)
    globalThis.document.body.append(element)

    renderHook(() => usePanelTitlebar({ current: element }, true, false))
    expect(element.style.getPropertyValue('--panel-titlebar-right')).toBe('500px')
  })

  it('ignores a pane-tools cluster pushed below the titlebar band (right rail inset)', () => {
    const tools = globalThis.document.createElement('div')
    tools.dataset.titlebarCluster = 'tools'
    tools.getBoundingClientRect = () => ({ ...rect(500, 384), bottom: 74, top: 40, y: 40 }) as DOMRect
    globalThis.document.body.append(tools)

    const element = globalThis.document.createElement('div')
    element.getBoundingClientRect = () => rect(0, 1000)
    globalThis.document.body.append(element)

    renderHook(() => usePanelTitlebar({ current: element }, true, false))
    expect(element.style.getPropertyValue('--panel-titlebar-right')).toBe('100px')
  })
})
