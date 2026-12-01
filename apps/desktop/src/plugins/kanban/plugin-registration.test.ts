import { afterEach, describe, expect, it, vi } from 'vitest'

// The real plugin context and contribution registry: this asserts what the
// host would actually be handed, not what the plugin source mentions.
// eslint-disable-next-line no-restricted-imports
import { PALETTE_AREA } from '@/app/command-palette/contrib'
// eslint-disable-next-line no-restricted-imports
import { ROUTES_AREA, SIDEBAR_NAV_AREA, SIDEBAR_SECTIONS_AREA } from '@/app/routes'
// eslint-disable-next-line no-restricted-imports
import { createPluginContext } from '@/contrib/plugin'
// eslint-disable-next-line no-restricted-imports
import { registry } from '@/contrib/registry'
// eslint-disable-next-line no-restricted-imports
import { setRuntimeI18nLocale } from '@/i18n/runtime'
// eslint-disable-next-line no-restricted-imports
import { KEYBINDS_AREA } from '@/lib/keybinds/actions'
// eslint-disable-next-line no-restricted-imports
import { STATUSBAR_AREAS } from '@/sdk/areas'

import type * as API from './api'
import { KANBAN_LOCALES } from './i18n'
import plugin from './plugin'

vi.mock('./api', async importOriginal => ({ ...(await importOriginal<typeof API>()), bindApi: () => () => {} }))

const disposers: (() => void)[] = []

afterEach(() => {
  disposers.splice(0).forEach(dispose => dispose())
  setRuntimeI18nLocale('en')
  vi.restoreAllMocks()
})

/** Every contribution the plugin hands the host, in any area, while it registers. */
function registerKanban() {
  const handed: { area: string; id: string }[] = []
  const many = registry.registerMany
  const one = registry.register

  vi.spyOn(registry, 'registerMany').mockImplementation(cs => {
    handed.push(...cs.map(c => ({ area: c.area, id: c.id })))

    return many(cs)
  })
  vi.spyOn(registry, 'register').mockImplementation(c => {
    handed.push({ area: c.area, id: c.id })

    return one(c)
  })

  plugin.register(createPluginContext('kanban', dispose => disposers.push(dispose)))

  return handed
}

const mine = (area: string) => registry.getArea(area).filter(c => c.source === 'plugin:kanban').map(c => c.id)

describe('kanban plugin registration', () => {
  it('contributes no status-bar count, while the page, blocked section, nav, palette and keybinds remain', () => {
    const handed = registerKanban()

    for (const area of Object.values(STATUSBAR_AREAS)) {
      expect(mine(area)).toEqual([])
    }

    // Nothing in any area carries the retired id, however it was registered.
    expect(handed.map(c => c.id)).not.toContain('count')

    expect(mine(ROUTES_AREA)).toEqual(['kanban:page'])
    expect(mine(SIDEBAR_SECTIONS_AREA)).toEqual(['kanban:blocked'])
    expect(mine(SIDEBAR_NAV_AREA)).toEqual(['kanban:nav'])
    expect(mine(PALETTE_AREA).sort()).toEqual(['kanban:new-task', 'kanban:open'])
    expect(mine(KEYBINDS_AREA).sort()).toEqual(['kanban:new-task', 'kanban:open'])
  })

  it('still contributes no count after a locale change re-registers the labels', () => {
    registerKanban()
    setRuntimeI18nLocale('ja')

    for (const area of Object.values(STATUSBAR_AREAS)) {
      expect(mine(area)).toEqual([])
    }

    const nav = registry.getArea(SIDEBAR_NAV_AREA).find(c => c.id === 'kanban:nav')

    expect((nav?.data as { label: string }).label).toBe(KANBAN_LOCALES.ja!.nav)
    expect(mine(SIDEBAR_NAV_AREA)).toEqual(['kanban:nav'])
  })
})
