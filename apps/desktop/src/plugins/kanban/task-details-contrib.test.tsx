import { KANBAN_TASK_DETAILS_AREA, type PluginRestOptions, useKanbanTaskDetails } from '@hermes/plugin-sdk'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

// Host fixtures register contributions and deliberately diverge ambient and selected owners.
// eslint-disable-next-line no-restricted-imports
import { setApiRequestConnection, setApiRequestProfile } from '@/api/client'
// eslint-disable-next-line no-restricted-imports
import { registry } from '@/contrib/registry'
// eslint-disable-next-line no-restricted-imports
import { registerPluginLocales } from '@/i18n/plugin-i18n'

import { $boardSlug, bindApi } from './api'
import { BoardTaskDrawer } from './board-task-drawer'
import { KANBAN_LOCALES } from './i18n'
import type { OpenTaskRequest } from './open-task'

vi.mock('@/hermes', () => ({ setApiRequestProfile: vi.fn() }))

let client: QueryClient
let disposers: (() => void)[]
const reads = vi.fn()
let failRead = false

function Consumer() {
  const details = useKanbanTaskDetails()
  reads(details)

  return <output data-testid="task-context">{JSON.stringify(details)}</output>
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  failRead = false
  reads.mockClear()
  setApiRequestConnection('ambient-other')
  setApiRequestProfile('ambient-profile')
  $boardSlug.set('ambient-board')
  disposers = [
    registerPluginLocales('kanban', KANBAN_LOCALES),
    registry.register({ area: KANBAN_TASK_DETAILS_AREA, id: 'task-details-test', render: () => <Consumer /> }),
    bindApi(async <T,>(path: string, _options?: PluginRestOptions) => {
      const url = new URL(path, 'http://fixture.invalid')

      if (url.pathname === '/profiles') { return { profiles: [] } as T }

      if (url.pathname === '/orchestration') { return { default_assignee: '' } as T }

      if (url.pathname.endsWith('/log')) { return { exists: false, content: '' } as T }

      if (failRead) { throw new Error('Task unavailable') }

      return {
        task: { id: url.pathname.split('/')[2], title: 'Selected task', status: 'todo', body: 'Body',
          diagnostics: [{ severity: 'warning', kind: 'fixture', title: 'Existing diagnostic', detail: 'Diagnostic detail', count: 1, actions: [] }] },
        comments: [], events: [], runs: [], links: { parents: [], children: [] }
      } as T
    }, { get: (_key, fallback) => fallback, set: vi.fn(), remove: vi.fn() }, () => vi.fn())
  ]
  $boardSlug.set('ambient-board')
})

afterEach(() => {
  cleanup()
  client.clear()

  for (const dispose of disposers) { dispose() }
  $boardSlug.set('')
  setApiRequestConnection(null)
  setApiRequestProfile(null)
})

function drawer(task: OpenTaskRequest | null) {
  return <QueryClientProvider client={client}>
    <BoardTaskDrawer board="ambient-board" columns={['todo', 'ready', 'done']} onChange={vi.fn()} task={task} />
  </QueryClientProvider>
}

it('mounts the SDK contribution above diagnostics with exact selected owner, task and board', async () => {
  const owner = { gateway: 'selected-connection', profile: 'selected-profile', board: 'selected-board' }
  const view = render(drawer({ taskId: 'same-id', board: owner.board, owner }))
  const contribution = await screen.findByTestId('task-context')
  expect(JSON.parse(contribution.textContent!)).toEqual({
    taskId: 'same-id', board: 'selected-board', ownerGatewayId: 'selected-connection', ownerProfileId: 'selected-profile'
  })
  const diagnostic = screen.getByText('Existing diagnostic')
  expect(contribution.compareDocumentPosition(diagnostic) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()

  // Same task id is not globally unique: a newly selected owner must replace the scope.
  view.rerender(drawer({ taskId: 'same-id', board: 'second-board', owner: { gateway: 'second-connection', profile: 'second-profile', board: 'second-board' } }))
  await screen.findByText(JSON.stringify({ taskId: 'same-id', board: 'second-board', ownerGatewayId: 'second-connection', ownerProfileId: 'second-profile' }))
  view.rerender(drawer({ taskId: 'next-id', board: 'third-board', owner: { gateway: 'third-connection', profile: 'third-profile', board: 'third-board' } }))
  await screen.findByText(JSON.stringify({ taskId: 'next-id', board: 'third-board', ownerGatewayId: 'third-connection', ownerProfileId: 'third-profile' }))
  view.rerender(drawer(null))
  expect(screen.queryByTestId('task-context')).toBeNull()
})

it('does not invent missing legacy owner fields from the ambient route', async () => {
  render(drawer({ taskId: 'legacy-task', board: 'ambient-board' }))
  await screen.findByTestId('task-context')
  expect(reads).toHaveBeenLastCalledWith({ taskId: 'legacy-task', board: 'ambient-board', ownerGatewayId: undefined, ownerProfileId: undefined })
})

it('returns null outside a drawer and removes disposed contributions', async () => {
  const outside = render(<Consumer />)
  expect(screen.getByTestId('task-context').textContent).toBe('null')
  outside.unmount()
  render(drawer({ taskId: 'loaded', board: 'ops', owner: { gateway: 'owner', board: 'ops' } }))
  await screen.findByTestId('task-context')
  expect(reads).toHaveBeenLastCalledWith({ taskId: 'loaded', board: 'ops', ownerGatewayId: 'owner', ownerProfileId: undefined })
  act(() => disposers[1]())
  expect(screen.queryByTestId('task-context')).toBeNull()
})

it('does not mount task contributions before a successful detail read', async () => {
  failRead = true
  render(drawer({ taskId: 'missing', board: 'ops', owner: { gateway: 'owner', profile: 'worker', board: 'ops' } }))
  expect(screen.queryByTestId('task-context')).toBeNull()
  await screen.findByText('Task unavailable')
  expect(reads).not.toHaveBeenCalled()
})
