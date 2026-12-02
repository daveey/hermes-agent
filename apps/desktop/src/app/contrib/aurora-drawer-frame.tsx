import { useStore } from '@nanostores/react'
import { type KeyboardEvent, type ReactNode, type PointerEvent as ReactPointerEvent, useState } from 'react'

import { Codicon } from '@/components/ui/codicon'
import { Tip } from '@/components/ui/tooltip'
import { Codecs, persistentAtom } from '@/lib/persisted'
import { cn } from '@/lib/utils'

export const AURORA_DRAWER_DEFAULT_WIDTH = 384
export const AURORA_DRAWER_MIN_WIDTH = 220
export const AURORA_DRAWER_MAX_WIDTH = 900
const KEY_STEP = 16

export const clampAuroraDrawerWidth = (width: number) =>
  Math.round(Math.min(AURORA_DRAWER_MAX_WIDTH, Math.max(AURORA_DRAWER_MIN_WIDTH, width)))

const widthCodec = {
  decode: (raw: string) => {
    const value = Number(raw)

    return Number.isFinite(value) ? clampAuroraDrawerWidth(value) : AURORA_DRAWER_DEFAULT_WIDTH
  },
  encode: (value: number) => (value === AURORA_DRAWER_DEFAULT_WIDTH ? null : String(value))
}

export const $auroraDrawerCollapsed = persistentAtom('hermes.desktop.auroraDrawer.collapsed', false, Codecs.bool)

export const $auroraDrawerWidth = persistentAtom(
  'hermes.desktop.auroraDrawer.width',
  AURORA_DRAWER_DEFAULT_WIDTH,
  widthCodec
)

const iconButton =
  'grid size-5 place-items-center rounded text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline focus-visible:outline-1'

// The right-hand Kanban drawer: minimizable to a thin strip, and resizable by
// dragging (or arrow-keying) its left edge. Both choices persist across launches.
export function AuroraDrawerFrame({ children }: { children: ReactNode }) {
  const collapsed = useStore($auroraDrawerCollapsed)
  const width = useStore($auroraDrawerWidth)
  const [dragging, setDragging] = useState(false)

  if (collapsed) {
    return (
      <aside
        aria-label="Aurora"
        className="flex w-7 shrink-0 flex-col items-center border-l border-border bg-background pt-1"
        data-collapsed=""
      >
        <Tip label="Expand Kanban panel" placement="right-rail">
          <button
            aria-expanded={false}
            aria-label="Expand Kanban panel"
            className={iconButton}
            onClick={() => $auroraDrawerCollapsed.set(false)}
            type="button"
          >
            <Codicon name="chevron-left" size="0.8125rem" />
          </button>
        </Tip>
      </aside>
    )
  }

  const startDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) {
      return
    }

    event.preventDefault()
    const startX = event.clientX
    const startWidth = width
    setDragging(true)

    // The handle is on the drawer's LEFT edge: dragging left widens it.
    const onMove = (move: globalThis.PointerEvent) =>
      $auroraDrawerWidth.set(clampAuroraDrawerWidth(startWidth - (move.clientX - startX)))

    const onUp = () => {
      window.removeEventListener('pointermove', onMove)
      setDragging(false)
    }

    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp, { once: true })
  }

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const delta = event.key === 'ArrowLeft' ? KEY_STEP : event.key === 'ArrowRight' ? -KEY_STEP : 0

    if (delta) {
      event.preventDefault()
      $auroraDrawerWidth.set(clampAuroraDrawerWidth(width + delta))
    }
  }

  return (
    <aside
      aria-label="Aurora"
      className="relative max-w-[60%] shrink-0 border-l border-border bg-background"
      style={{ width }}
    >
      <div
        aria-label="Resize Kanban panel"
        aria-orientation="vertical"
        aria-valuemax={AURORA_DRAWER_MAX_WIDTH}
        aria-valuemin={AURORA_DRAWER_MIN_WIDTH}
        aria-valuenow={width}
        className="group/asash absolute inset-y-0 left-0 z-10 w-1.5 -translate-x-1/2 cursor-col-resize"
        onDoubleClick={() => $auroraDrawerWidth.set(AURORA_DRAWER_DEFAULT_WIDTH)}
        onKeyDown={onKeyDown}
        onPointerDown={startDrag}
        role="separator"
        tabIndex={0}
        title="Drag to resize · double-click to reset"
      >
        <div
          className={cn(
            'absolute inset-y-0 left-1/2 w-px -translate-x-1/2 transition-colors',
            dragging ? 'bg-(--ui-stroke-secondary)' : 'group-hover/asash:bg-(--ui-stroke-secondary)'
          )}
        />
      </div>
      <Tip label="Minimize Kanban panel">
        <button
          aria-expanded
          aria-label="Minimize Kanban panel"
          className={cn(iconButton, 'absolute top-1.5 right-1 z-10')}
          onClick={() => $auroraDrawerCollapsed.set(true)}
          type="button"
        >
          <Codicon name="chevron-right" size="0.8125rem" />
        </button>
      </Tip>
      <div className={cn('h-full min-w-0', dragging && 'pointer-events-none select-none')}>{children}</div>
    </aside>
  )
}
