/**
 * Kanban — the founding plugin use case, now pure SDK-consumer work: a
 * first-class `/kanban` board page + sidebar nav row + blocked-tasks section,
 * all reusing the existing `plugins/kanban/dashboard/plugin_api.py` REST router
 * through `ctx.rest` (namespace-scoped to `/api/plugins/kanban`). No new
 * backend, no core edits.
 *
 * Ships OFF by default (`defaultEnabled: false`): it inventories in
 * Capabilities ▸ Plugins and registers nothing until the user flips the switch.
 */

import './kanban.css'

import {
  type HermesPlugin,
  host,
  type KeybindContribution,
  KEYBINDS_AREA,
  PALETTE_AREA,
  type PaletteContribution,
  type RouteContribution,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA,
  SIDEBAR_SECTIONS_AREA,
  type SidebarNavContribution,
  useValue
} from '@hermes/plugin-sdk'

import { bindApi, rememberTaskOwner } from './api'
import { $blockedSectionOpen, BlockedTasksSection } from './blocked-section'
import { KanbanBoardPage } from './board'
import { $cardSet, CardSetBoard, installCardSetHook } from './card-set'
import { KANBAN_LOCALES } from './i18n'
import { $openTaskRequest, installOpenTaskHook } from './open-task'
import { $newTaskLane } from './ui'

const plugin: HermesPlugin = {
  id: 'kanban',
  name: 'Kanban',
  description: 'Multi-agent task board — board page, sidebar entry, and blocked-tasks section.',
  defaultEnabled: false,
  register(ctx) {
    ctx.i18n.register(KANBAN_LOCALES)
    // [daveey] Completions never pop a card (the board/session already show
    // them); blocked cards live in the left pane's Blocked section instead of
    // a toast, keeping only the away-from-Hermes OS notification.
    ctx.onDispose(
      bindApi(ctx.rest, ctx.storage, ctx.socket, {
        os: ctx.os,
        quiet: { silent: ['completed'], toastless: ['blocked'] },
        t: ctx.i18n.t
      })
    )

    // [daveey] window.__hermesKanbanOpenTask(id, board?, gateway?) for disk plugins.
    ctx.onDispose(installOpenTaskHook({ navigate: path => host.navigate(path), rememberOwner: rememberTaskOwner }))
    // All existing intent producers (Blocked, notification Open, and New task) win over a card set.
    ctx.onDispose($openTaskRequest.listen(request => { if (request) { $cardSet.set(null) } }))
    ctx.onDispose($newTaskLane.listen(lane => { if (lane) { $cardSet.set(null) } }))
    ctx.onDispose(installCardSetHook({ navigate: path => host.navigate(path) }))
    ctx.onDispose(() => $cardSet.set(null))
    const BoardPage = () => useValue($cardSet) ? <CardSetBoard rest={ctx.rest} /> : <KanbanBoardPage />

    $blockedSectionOpen.set(ctx.storage.get('blockedSectionOpen', true))
    ctx.onDispose($blockedSectionOpen.listen(value => ctx.storage.set('blockedSectionOpen', value)))

    // The plugin command pattern: ONE action id (`kanban.newTask`) wired into
    // two areas — a keybind (dispatch + rebindable panel row) and a palette row
    // whose `action` field points back at it, so ⌘K shows the live combo. The
    // handler is route-independent: it navigates to the page and parks the
    // request in `$newTaskLane`, so the hotkey works from anywhere, not just
    // while the board happens to be mounted.
    //
    // ⌘⌥N / Ctrl+Alt+N: `mod+n` is `session.new` and `mod+shift+n` is
    // `session.newWindow`, both core built-ins a plugin can't shadow. Adding
    // Alt keeps the "N for new" mnemonic on a chord core leaves free — it uses
    // `alt` only for the `mod+alt+1…9` profile slots, never with a letter. That
    // makes ⌘⌥<letter> the natural namespace for plugin commands.
    const newTask = () => {
      $newTaskLane.set('triage')
      host.navigate('/kanban')
    }

    ctx.registerMany([
      {
        id: 'page',
        area: ROUTES_AREA,
        data: { path: '/kanban' } satisfies RouteContribution,
        render: () => <BoardPage />
      },
      {
        id: 'blocked',
        area: SIDEBAR_SECTIONS_AREA,
        order: 10,
        render: () => <BlockedTasksSection />
      }
    ])

    const registerLabels = () =>
      ctx.registerMany([
        {
          id: 'nav',
          area: SIDEBAR_NAV_AREA,
          order: 50,
          data: { codicon: 'project', label: ctx.i18n.t('nav'), path: '/kanban' } satisfies SidebarNavContribution
        },
        {
          id: 'open',
          area: PALETTE_AREA,
          data: {
            id: 'kanban.open',
            action: 'kanban.open',
            label: ctx.i18n.t('openBoard'),
            keywords: ['kanban', 'board', 'tasks', 'agents'],
            run: () => host.navigate('/kanban')
          } satisfies PaletteContribution
        },
        {
          id: 'new-task',
          area: PALETTE_AREA,
          data: {
            id: 'kanban.newTask',
            action: 'kanban.newTask',
            label: ctx.i18n.t('newTaskCommand'),
            keywords: ['kanban', 'task', 'new', 'create', 'triage'],
            run: newTask
          } satisfies PaletteContribution
        },
        // [daveey] ⌘⇧K / Ctrl+Shift+K opens the board from anywhere. Fork:
        // upstream's composer used this chord for "send next queued", which
        // moved to ⌘⌥K so the board gets the shorter chord.
        {
          id: 'open',
          area: KEYBINDS_AREA,
          data: {
            id: 'kanban.open',
            category: 'navigation',
            defaults: ['mod+shift+k'],
            label: ctx.i18n.t('openBoard'),
            run: () => host.navigate('/kanban')
          } satisfies KeybindContribution
        },
        {
          id: 'new-task',
          area: KEYBINDS_AREA,
          data: {
            id: 'kanban.newTask',
            category: 'view',
            defaults: ['mod+alt+n'],
            label: ctx.i18n.t('newTaskCommand'),
            run: newTask
          } satisfies KeybindContribution
        }
      ])

    let disposeLabels = registerLabels()
    ctx.i18n.onLocaleChange(() => {
      disposeLabels()
      disposeLabels = registerLabels()
    })
  }
}

export default plugin
