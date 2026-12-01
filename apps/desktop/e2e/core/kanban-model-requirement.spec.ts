/**
 * Kanban cards carry a class requirement, never a concrete model: the two
 * Desktop producers (the New task form and the task drawer's Model row),
 * driven in the real app against the real backend and read back from the
 * board's own database.
 *
 *  1. The New task form offers only "Profile default" and class:* and the card
 *     it creates stores the chosen class with the `auto` provider.
 *  2. The drawer puts that card back on the profile default: both columns NULL.
 *  3. A card that still stores a concrete model from before the rule (seeded
 *     straight into the sandbox board, the only way such a row can exist now)
 *     shows as "Profile default"; choosing a class replaces the stored model
 *     and provider, and no card on the board keeps a concrete one.
 *
 * Nothing here may run a card. Every Desktop write is followed by a
 * `POST /dispatch` nudge that ignores `kanban.dispatch_in_gateway`, so the
 * fence is the cards themselves: both stay in Triage with no assignee, which
 * the dispatcher never claims. The gateway's own dispatcher and the Triage
 * decomposer are switched off as well, and the only provider is the scripted
 * local one. The test ends by checking that no run row exists and that the
 * provider never saw either card.
 */

import * as path from 'node:path'
import { DatabaseSync } from 'node:sqlite'

import { expect, type Locator, type Page, test } from '@playwright/test'

import {
  coreAppEnv,
  type CoreSandbox,
  createCoreSandbox,
  hermesCli,
  launchCoreApp,
  sandboxProcesses,
  stopSandboxGateway,
  waitForInteractive,
  writeProviderHome
} from './harness'
import { startScriptedProvider } from './provider'

const nonce = Math.random()
  .toString(36)
  .slice(2, 8)
  .replace(/[^a-z0-9]/g, 'x')
  .padEnd(4, 'q')

const LEGACY_TITLE = `Legacy pinned ${nonce}`
const NEW_TITLE = `Routed card ${nonce}`
const LEGACY_PIN = { model: 'gpt-6-luna', provider: 'openai-codex' }
const CLASSES = ['class:fast', 'class:standard', 'class:deep', 'class:carbon', 'class:neon']

// English copy of the Kanban plugin (src/plugins/kanban/i18n.ts); the sandbox has no locale override.
const COPY = {
  assignee: 'Assignee',
  close: 'Close',
  createTask: 'Create task',
  modelInherit: 'Profile default',
  newTask: 'New task',
  parked: "unassigned (parked — won't run)",
  titlePlaceholderTriage: 'Rough idea — a specifier will flesh it out'
}

const KANBAN_CONFIG = `kanban:
  dispatch_in_gateway: false
  auto_decompose: false
`

interface StoredCard {
  assignee: null | string
  current_run_id: null | number
  id: string
  model_override: null | string
  provider_override: null | string
  status: string
  title: string
}

const boardDb = (sandbox: CoreSandbox) => path.join(sandbox.hermesHome, 'kanban.db')

/** Every card on the sandbox board plus its run count, read-only; null while the file is mid-checkpoint. */
function storedBoard(sandbox: CoreSandbox): null | { cards: StoredCard[]; runs: number } {
  let db: DatabaseSync | undefined

  try {
    db = new DatabaseSync(boardDb(sandbox), { readOnly: true })

    const cards = db
      .prepare(
        'SELECT id, title, status, assignee, current_run_id, model_override, provider_override FROM tasks ORDER BY created_at, id'
      )
      .all() as unknown as StoredCard[]

    const runs = (db.prepare('SELECT COUNT(*) AS n FROM task_runs').get() as { n: number }).n

    return { cards, runs }
  } catch {
    return null
  } finally {
    db?.close()
  }
}

/** `model/provider` as stored for the card titled `title` ('' = no such card yet, or the read was transient). */
function storedRequirement(sandbox: CoreSandbox, title: string): string {
  const card = storedBoard(sandbox)?.cards.find(row => row.title === title)

  return card ? `${card.model_override ?? 'NULL'}/${card.provider_override ?? 'NULL'}` : ''
}

/** A pre-rule row: created by the CLI, then given the concrete model the rule no longer lets any producer write. */
function seedLegacyPinnedCard(sandbox: CoreSandbox): string {
  const created = hermesCli(sandbox, ['kanban', 'create', LEGACY_TITLE, '--triage', '--json'])
  expect(created.code, created.output).toBe(0)

  const db = new DatabaseSync(boardDb(sandbox))

  try {
    const changed = db
      .prepare('UPDATE tasks SET model_override = ?, provider_override = ? WHERE title = ?')
      .run(LEGACY_PIN.model, LEGACY_PIN.provider, LEGACY_TITLE)

    expect(Number(changed.changes), 'exactly the one CLI-created card was seeded').toBe(1)

    return (db.prepare('SELECT id FROM tasks WHERE title = ?').get(LEGACY_TITLE) as { id: string }).id
  } finally {
    db.close()
  }
}

const modelSelect = (scope: Locator) => scope.getByRole('combobox', { name: COPY.modelInherit, exact: true })

const optionValues = (select: Locator) =>
  select.locator('option').evaluateAll(options => options.map(option => (option as HTMLOptionElement).value))

async function openDrawer(page: Page, title: string): Promise<Locator> {
  await page.locator('[data-slot="kanban-card"]', { hasText: title }).click()
  const drawer = page.getByRole('dialog').filter({ has: page.getByRole('heading', { name: title }) })
  await expect(drawer, `the drawer for "${title}" opened`).toBeVisible()
  await expect(modelSelect(drawer), 'the drawer loaded the card detail').toBeVisible()

  return drawer
}

test('the New task form and the drawer store a class requirement, never a concrete model', async () => {
  test.setTimeout(240_000)
  const provider = await startScriptedProvider()
  const sandbox = createCoreSandbox('kanban-model-requirement')
  writeProviderHome(sandbox.hermesHome, provider.url, KANBAN_CONFIG)
  const legacyId = seedLegacyPinnedCard(sandbox)

  expect(storedRequirement(sandbox, LEGACY_TITLE), 'the legacy row holds a concrete model before the app starts').toBe(
    `${LEGACY_PIN.model}/${LEGACY_PIN.provider}`
  )

  const { app, page } = await launchCoreApp(coreAppEnv(sandbox))
  let closed = false

  try {
    await waitForInteractive(app, page)
    // Kanban ships off by default; this is the choice the Plugins settings toggle persists.
    await page.evaluate(() =>
      localStorage.setItem('hermes.desktop.pluginDecisions.v2', JSON.stringify({ kanban: true }))
    )
    await page.reload()
    await waitForInteractive(app, page)
    await page.evaluate(() => {
      window.location.hash = '#/kanban'
    })
    await expect(
      page.locator('[data-slot="kanban-card"]', { hasText: LEGACY_TITLE }),
      'the board page shows the seeded card'
    ).toBeVisible()

    await test.step('New task form: only class choices, and the created card stores class + auto', async () => {
      await page.getByRole('button', { name: COPY.newTask, exact: true }).first().click()
      const form = page.getByRole('dialog').filter({ has: page.getByPlaceholder(COPY.titlePlaceholderTriage) })
      await expect(form).toBeVisible()
      expect(await optionValues(modelSelect(form)), 'the form offers the profile default and classes only').toEqual([
        '',
        ...CLASSES
      ])

      await form.getByPlaceholder(COPY.titlePlaceholderTriage).fill(NEW_TITLE)
      // Parked: no assignee, so no dispatcher pass can ever claim this card.
      await form.locator('label', { hasText: COPY.assignee }).getByRole('combobox').click()
      await page.getByRole('option', { name: COPY.parked, exact: true }).click()
      await modelSelect(form).selectOption('class:fast')
      await form.getByRole('button', { name: COPY.createTask, exact: true }).click()

      await expect
        .poll(() => storedRequirement(sandbox, NEW_TITLE), {
          message: 'the created card stores the class',
          timeout: 60_000
        })
        .toBe('class:fast/auto')
      await expect(form, 'the form closed after the create').toBeHidden()
    })

    await test.step('drawer: back to the profile default clears both columns', async () => {
      // Open through the shipped cross-plugin navigation entry, not the board
      // list's asynchronous facts projection. This tests the real drawer's
      // submission, not how soon a newly created card appears in that list.
      const newId = storedBoard(sandbox)!.cards.find(card => card.title === NEW_TITLE)!.id

      const opened = await page.evaluate(id => {
        const open = (window as unknown as Record<string, unknown>).__hermesKanbanOpenTask as
          | ((taskId: string) => boolean)
          | undefined

        return open?.(id)
      }, newId)

      expect(opened, 'the installed Kanban navigation hook accepted the persisted card').toBe(true)
      const drawer = page.getByRole('dialog').filter({ has: page.getByRole('heading', { name: NEW_TITLE }) })
      await expect(drawer, 'the actual drawer opened through the cross-plugin entry').toBeVisible()
      await expect(modelSelect(drawer)).toHaveValue('class:fast')
      await modelSelect(drawer).selectOption('')

      await expect
        .poll(() => storedRequirement(sandbox, NEW_TITLE), { message: 'the requirement was cleared', timeout: 60_000 })
        .toBe('NULL/NULL')
      await drawer.getByRole('button', { name: COPY.close, exact: true }).click()
      await expect(drawer).toBeHidden()
    })

    await test.step('drawer on a pre-rule card: the concrete model is not offered, and a class replaces it', async () => {
      const drawer = await openDrawer(page, LEGACY_TITLE)
      await expect(modelSelect(drawer), 'a stored concrete model reads as the profile default').toHaveValue('')
      expect(await optionValues(modelSelect(drawer))).toEqual(['', ...CLASSES])
      await modelSelect(drawer).selectOption('class:deep')

      await expect
        .poll(() => storedRequirement(sandbox, LEGACY_TITLE), {
          message: 'the class replaced the pin',
          timeout: 60_000
        })
        .toBe('class:deep/auto')
      await drawer.getByRole('button', { name: COPY.close, exact: true }).click()
      await expect(drawer).toBeHidden()
    })

    await test.step('nothing ran, and no card keeps a concrete model', async () => {
      const board = storedBoard(sandbox)
      expect(board, 'the board database is readable').not.toBeNull()
      expect(
        board!.cards.map(card => ({
          assignee: card.assignee,
          id: card.id === legacyId ? 'legacy' : 'new',
          requirement: `${card.model_override ?? 'NULL'}/${card.provider_override ?? 'NULL'}`,
          run: card.current_run_id,
          status: card.status
        }))
      ).toEqual([
        { assignee: null, id: 'legacy', requirement: 'class:deep/auto', run: null, status: 'triage' },
        { assignee: null, id: 'new', requirement: 'NULL/NULL', run: null, status: 'triage' }
      ])
      expect(board!.runs, 'no card was ever claimed or spawned').toBe(0)
      expect(
        provider.completions.filter(rec => /Legacy pinned|Routed card/.test(JSON.stringify(rec.body ?? null))).length,
        'the provider never received either card'
      ).toBe(0)
    })

    await app.close()
    closed = true
    const stopped = stopSandboxGateway(sandbox)
    expect(stopped.code, stopped.output).toBe(0)
    await expect
      .poll(() => sandboxProcesses(sandbox).map(proc => `${proc.pid} ${proc.cmdline.slice(0, 120)}`), {
        message: 'no sandbox process survives quit + hermes gateway stop',
        timeout: 60_000
      })
      .toEqual([])
  } finally {
    await test.info().attach('sandbox-board', {
      body: JSON.stringify(storedBoard(sandbox), null, 2),
      contentType: 'application/json'
    })
    await test.info().attach('sandbox-provider-requests', {
      body: JSON.stringify(provider.completions.map(rec => rec.body ?? null), null, 2),
      contentType: 'application/json'
    })

    if (!closed) {
      await app.close().catch(() => undefined)
    }

    await provider.close()
    sandbox.cleanup()
  }
})
