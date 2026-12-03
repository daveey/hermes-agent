import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import { StatusbarControls, type StatusbarItem } from '@/app/shell/statusbar-controls'
import { $shellChoice } from '@/store/shell-variant'
import { stubMenuDomApis, stubResizeObserver } from '@/test/jsdom'

beforeAll(() => {
  stubResizeObserver()
  stubMenuDomApis()
})

beforeEach(() => $shellChoice.set(false))

afterEach(() => {
  cleanup()
  $shellChoice.set(null)
})

const icon = <svg data-testid="pill-icon" />

function bar(items: StatusbarItem[], sidebar = false) {
  render(
    <MemoryRouter>
      <StatusbarControls items={items} sidebar={sidebar} />
    </MemoryRouter>
  )
}

describe('compact statusbar items', () => {
  it('draws only the icon, names it by its label, and still acts on click', () => {
    const onSelect = vi.fn()

    bar([
      {
        compact: true,
        icon,
        id: 'version-client',
        label: 'client v1.2.3',
        onSelect,
        title: 'Desktop v1.2.3',
        variant: 'action'
      }
    ])

    expect(screen.queryByText('client v1.2.3')).toBeNull()
    expect(screen.getByTestId('pill-icon')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'client v1.2.3' }))
    expect(onSelect).toHaveBeenCalledOnce()
  })

  it('names a compact text readout by its label', () => {
    bar([
      {
        compact: true,
        icon,
        id: 'prompt-cache',
        label: 'Cache live · 4m',
        title: 'Prompt cache is live',
        variant: 'text'
      }
    ])

    expect(screen.queryByText('Cache live · 4m')).toBeNull()
    expect(screen.getByRole('img', { name: 'Cache live · 4m' })).toBeTruthy()
  })

  it('keeps the label of a non-compact item (control)', () => {
    bar([{ icon, id: 'version-client', label: 'client v1.2.3 (update)', variant: 'action' }])

    expect(screen.getByText('client v1.2.3 (update)')).toBeTruthy()
  })

  it('spells the label out in the sidebar list, where width is free', () => {
    bar(
      [
        {
          compact: true,
          icon,
          id: 'prompt-cache',
          label: 'Cache live · 4m',
          toggleLabel: 'Prompt cache',
          variant: 'text'
        }
      ],
      true
    )

    expect(screen.getByText('Cache live · 4m')).toBeTruthy()
  })

  it('renders a tooltip on a compact menu trigger even without item.title', async () => {
    bar([
      {
        compact: true,
        detail: 'Switch connection',
        icon,
        id: 'connection-menu',
        label: 'Gateway A',
        menuItems: [{ id: 'local', label: 'This device' }],
        variant: 'menu'
      }
    ])

    const trigger = screen.getByRole('button', { name: 'Gateway A' })
    fireEvent.pointerMove(trigger)
    fireEvent.mouseEnter(trigger)
    const tooltip = await screen.findByRole('tooltip')
    expect(tooltip.textContent).toContain('Gateway A')
    expect(tooltip.textContent).toContain('Switch connection')
  })
})
