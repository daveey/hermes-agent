import type { PluginRestOptions } from '@hermes/plugin-sdk'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// Test harness drives the host's request scope, as a connection switch does.
// eslint-disable-next-line no-restricted-imports
import { setApiRequestConnection, setApiRequestProfile } from '@/api/client'
// Test harness supplies the host's locale registration, as plugin loading does.
// eslint-disable-next-line no-restricted-imports
import { registerPluginLocales } from '@/i18n/plugin-i18n'
// Test harness reads the host's toast stack.
// eslint-disable-next-line no-restricted-imports
import { $notifications, clearNotifications } from '@/store/notifications'

import { bindApi, taskKey } from './api'
import { TaskDrawer } from './drawer'
import { en, KANBAN_LOCALES } from './i18n'
import type { KanbanTaskDetail } from './types'

vi.mock('@/hermes', () => ({ setApiRequestProfile: vi.fn() }))

const legacyDetail: Omit<KanbanTaskDetail, 'attachments'> = {
  task: { id: 't_example', title: 'Example task', body: 'Keep this description readable.', status: 'todo' },
  comments: [{ id: 1, author: 'test', body: 'Keep this comment readable.', created_at: 0 }],
  events: [],
  links: { parents: [], children: [] },
  runs: []
}

let detail: object
let client: QueryClient
let disposeApi: () => void
let disposeLocales: () => void
// A GET path whose next read fails once (a dropped first read that React Query then retries).
let failOnce = new Set<string>()
// A GET path whose every read fails (gateway unreachable, task gone, a very slow link timing out).
let failAlways = new Set<string>()

const rest = vi.fn(async (path: string, options?: PluginRestOptions): Promise<unknown> => {
  if (!options?.method && (failOnce.delete(path) || failAlways.has(path))) {
    throw new Error(`dropped read: ${path}`)
  }

  if (path === '/tasks/t_example/attachments' && options?.method === 'POST') {
    detail = { ...legacyDetail, attachments: [{ id: 1, filename: options.upload?.filename }] }

    return { ok: true }
  }

  if (path.startsWith('/tasks/t_example/comments') && options?.method === 'POST') {
    return { ok: true }
  }

  if (path === '/tasks/t_example') {
    return detail
  }

  if (path.startsWith('/tasks/t_example/log?')) {
    return { exists: false, content: '', size_bytes: 0, truncated: false }
  }

  if (path === '/profiles') {
    return { profiles: [] }
  }

  if (path === '/orchestration') {
    return { default_assignee: '' }
  }

  throw new Error(`Unexpected REST request: ${path}`)
})

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  disposeLocales = registerPluginLocales('kanban', KANBAN_LOCALES)
  disposeApi = bindApi(
    async <T,>(path: string, options?: PluginRestOptions) => (await rest(path, options)) as T,
    { get: (_key, fallback) => fallback, set: vi.fn(), remove: vi.fn() },
    () => vi.fn()
  )
})

afterEach(() => {
  failOnce = new Set()
  failAlways = new Set()
  setApiRequestConnection(null)
  setApiRequestProfile(null)
  clearNotifications()
  vi.unstubAllGlobals()
  cleanup()
  client.clear()
  disposeApi()
  disposeLocales()
  vi.clearAllMocks()
})

function openDrawer() {
  return render(
    <QueryClientProvider client={client}>
      <TaskDrawer columns={['todo', 'ready', 'done']} id="t_example" onClose={vi.fn()} onOpen={vi.fn()} />
    </QueryClientProvider>
  )
}

describe('task attachment compatibility', () => {
  it('downloads the persisted attachment through its original remote owner', async () => {
    const save = vi.fn().mockResolvedValue({ saved: true })
    vi.stubGlobal('hermesDesktop', { saveGatewayFile: save })
    setApiRequestConnection('remote-owner')
    setApiRequestProfile('research')
    detail = {
      ...legacyDetail,
      attachments: [{ id: 42, filename: 'report.md', stored_path: '/persisted/attachments/report.md' }]
    }
    openDrawer()
    const download = await screen.findByRole('button', { name: 'Download report.md' })
    setApiRequestConnection('other-host')
    setApiRequestProfile('other-profile')
    fireEvent.click(download)
    await waitFor(() =>
      expect(save).toHaveBeenCalledWith({
        connectionId: 'remote-owner',
        profile: 'research',
        path: '/persisted/attachments/report.md',
        suggestedName: 'report.md'
      })
    )
    await waitFor(() => expect($notifications.get()[0]).toMatchObject({ kind: 'info', message: 'Saved' }))
  })

  it('keeps a local-backend attachment on this computer after switching to a remote', async () => {
    const save = vi.fn().mockResolvedValue({ saved: true })
    vi.stubGlobal('hermesDesktop', { saveGatewayFile: save })
    setApiRequestConnection('local')
    detail = {
      ...legacyDetail,
      attachments: [{ id: 7, filename: 'notes.txt', stored_path: '/home/me/.hermes/kanban/notes.txt' }]
    }
    openDrawer()
    const download = await screen.findByRole('button', { name: 'Download notes.txt' })
    setApiRequestConnection('remote-host')
    fireEvent.click(download)
    await waitFor(() =>
      expect(save).toHaveBeenCalledWith({
        connectionId: 'local',
        path: '/home/me/.hermes/kanban/notes.txt',
        suggestedName: 'notes.txt'
      })
    )
  })

  it('disables downloads with no persisted path instead of guessing a workspace path', async () => {
    detail = { ...legacyDetail, attachments: [{ id: 1, filename: 'gone.md' }] }
    openDrawer()
    const button = await screen.findByRole('button', { name: 'Download gone.md' })
    expect((button as HTMLButtonElement).disabled).toBe(true)
  })

  it('reports a failed download and allows retry', async () => {
    const save = vi.fn().mockRejectedValue(new Error('File not found'))
    vi.stubGlobal('hermesDesktop', { saveGatewayFile: save })
    detail = { ...legacyDetail, attachments: [{ id: 1, filename: 'gone.md', stored_path: '/persisted/gone.md' }] }
    openDrawer()
    const button = await screen.findByRole('button', { name: 'Download gone.md' })
    fireEvent.click(button)
    await waitFor(() =>
      expect($notifications.get()[0]).toMatchObject({
        kind: 'error',
        message: 'File not found',
        title: 'Download failed'
      })
    )
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false))
    save.mockResolvedValueOnce({ saved: true })
    fireEvent.click(button)
    await waitFor(() => expect(save).toHaveBeenCalledTimes(2))
  })

  it('disables a pending download and treats save-dialog cancellation quietly', async () => {
    let finish!: (value: { saved: boolean; canceled: boolean }) => void

    const save = vi.fn(
      () =>
        new Promise(resolve => {
          finish = resolve
        })
    )

    vi.stubGlobal('hermesDesktop', { saveGatewayFile: save })
    detail = { ...legacyDetail, attachments: [{ id: 1, filename: 'report.md', stored_path: '/persisted/report.md' }] }
    openDrawer()
    const button = await screen.findByRole('button', { name: 'Download report.md' })
    fireEvent.click(button)
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(true))
    fireEvent.click(button)
    expect(save).toHaveBeenCalledOnce()
    await act(async () => finish({ saved: false, canceled: true }))
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false))
    expect($notifications.get()).toEqual([])
  })

  it.each([{}, { attachments: null }])(
    'keeps older task details usable without attachment controls (%j)',
    async extra => {
      detail = { ...legacyDetail, ...extra }
      openDrawer()

      expect(await screen.findByRole('heading', { name: legacyDetail.task.title })).toBeTruthy()
      expect(screen.getByText(legacyDetail.task.body!)).toBeTruthy()
      expect(screen.getByText(legacyDetail.comments[0].body)).toBeTruthy()
      expect(screen.queryByRole('button', { name: en.uploadAttachment })).toBeNull()
      expect(screen.queryByText(en.noAttachments)).toBeNull()

      // A later backend response restores the capability without remounting.
      detail = { ...legacyDetail, attachments: [] }
      await act(() => client.invalidateQueries({ queryKey: taskKey('local', '', legacyDetail.task.id) }))
      expect(await screen.findByRole('button', { name: en.uploadAttachment })).toBeTruthy()
      expect(screen.getByText(en.noAttachments)).toBeTruthy()
    }
  )

  it('keeps upload and attachment rendering working for a supported empty list', async () => {
    detail = { ...legacyDetail, attachments: [] }
    openDrawer()
    const upload = await screen.findByRole('button', { name: en.uploadAttachment })
    expect(screen.getByText(en.noAttachments)).toBeTruthy()

    // The modal portals out of the render container; query inside the dialog.
    const input = screen.getByRole('dialog').querySelector<HTMLInputElement>('input[type="file"]')!
    const click = vi.spyOn(input, 'click')
    fireEvent.click(upload)
    expect(click).toHaveBeenCalledOnce()

    const file = new File(['example'], 'example.txt', { type: 'text/plain' })
    const bytes = new ArrayBuffer(7)
    // jsdom's File lacks arrayBuffer; the upload still uses the real REST adapter.
    Object.defineProperty(file, 'arrayBuffer', { value: async () => bytes })
    fireEvent.change(input, { target: { files: [file] } })

    await waitFor(() =>
      expect(rest).toHaveBeenCalledWith('/tasks/t_example/attachments', {
        method: 'POST',
        upload: { filename: file.name, contentType: file.type, bytes }
      })
    )
    expect(await screen.findByText(file.name)).toBeTruthy()
    expect(screen.queryByText(en.noAttachments)).toBeNull()
  })

  it('attaches files dropped anywhere on the task dialog', async () => {
    detail = { ...legacyDetail, attachments: [] }
    openDrawer()
    await screen.findByRole('button', { name: en.uploadAttachment })
    const dialog = screen.getByRole('dialog')

    const file = new File(['example'], 'dropped.txt', { type: 'text/plain' })
    const bytes = new ArrayBuffer(7)
    Object.defineProperty(file, 'arrayBuffer', { value: async () => bytes })
    const dataTransfer = { types: ['Files'], files: [file], dropEffect: 'none' }

    fireEvent.dragEnter(dialog, { dataTransfer })
    expect(await screen.findByText(en.dropToAttach)).toBeTruthy()
    fireEvent.drop(dialog, { dataTransfer })

    await waitFor(() =>
      expect(rest).toHaveBeenCalledWith('/tasks/t_example/attachments', {
        method: 'POST',
        upload: { filename: 'dropped.txt', contentType: 'text/plain', bytes }
      })
    )
    expect(await screen.findByText('dropped.txt')).toBeTruthy()
    expect(screen.queryByText(en.dropToAttach)).toBeNull()
  })
})

describe('task modal dialog', () => {
  it('tags the reads of each open foreground, so a slow link never skips a re-open; refetches stay polls', async () => {
    detail = { ...legacyDetail, attachments: [] }

    const priorities = (match: (path: string) => boolean) =>
      rest.mock.calls
        .filter(([path, options]) => match(path) && !options?.method)
        .map(([, options]) => options?.priority)

    const taskReads = () => priorities(path => path === '/tasks/t_example')

    const logReads = () => priorities(path => path.startsWith('/tasks/t_example/log?'))

    const first = openDrawer()
    await waitFor(() => expect(taskReads()).toEqual(['foreground']))
    await waitFor(() => expect(logReads()).toEqual(['foreground']))

    // The socket invalidation / interval heartbeat of the same open: a background poll, thinned on a slow link.
    await act(async () => {
      await client.invalidateQueries({ queryKey: ['kanban'] })
    })
    await waitFor(() => expect(taskReads()).toEqual(['foreground', undefined]))
    await waitFor(() => expect(logReads()).toEqual(['foreground', undefined]))

    // Closing and re-opening the same task within seconds (cache still warm) is the user's read again.
    first.unmount()
    openDrawer()
    await waitFor(() => expect(taskReads()).toEqual(['foreground', undefined, 'foreground']))
    await waitFor(() => expect(logReads()).toEqual(['foreground', undefined, 'foreground']))
  })

  it('keeps a retried first read foreground: a read counts as delivered only once it answered', async () => {
    detail = { ...legacyDetail, attachments: [] }
    // The shared client retries a failed query (React Query's default retry: 3).
    client = new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 0 } } })
    failOnce = new Set(['/tasks/t_example'])

    const taskReads = () =>
      rest.mock.calls
        .filter(([path, options]) => path === '/tasks/t_example' && !options?.method)
        .map(([, options]) => options?.priority)

    openDrawer()
    await screen.findByText('Keep this description readable.')
    expect(taskReads()).toEqual(['foreground', 'foreground'])
  })

  it('makes the refetches of a kind whose reads all fail polls once its first fetch spent its retries', async () => {
    detail = { ...legacyDetail, attachments: [] }
    client = new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 0 } } })
    failAlways = new Set(['/tasks/t_example'])

    const taskReads = () =>
      rest.mock.calls
        .filter(([path, options]) => path === '/tasks/t_example' && !options?.method)
        .map(([, options]) => options?.priority)

    openDrawer()
    // The open's read and its retry are the user's.
    await waitFor(() =>
      expect(client.getQueryCache().findAll({ predicate: q => q.state.status === 'error' })).toHaveLength(1)
    )
    expect(taskReads()).toEqual(['foreground', 'foreground'])

    // The interval refetch after the retries ran out (and its own retry) is a background poll, thinned on a slow link.
    await act(async () => {
      await client.refetchQueries({ queryKey: ['kanban'] })
    })
    await waitFor(() => expect(taskReads()).toEqual(['foreground', 'foreground', undefined, undefined]))
  })

  it('makes the reads of a fetch that replaced a failed one during its retry delay polls', async () => {
    detail = { ...legacyDetail, attachments: [] }
    // A retry delay far longer than the test: the invalidation below cancels it, so the retry cannot race it.
    client = new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 10_000 } } })

    const taskReads = () =>
      rest.mock.calls
        .filter(([path, options]) => path === '/tasks/t_example' && !options?.method)
        .map(([, options]) => options?.priority)

    const taskQuery = () => client.getQueryCache().find({ exact: false, queryKey: ['kanban', 'task'] })

    // A first open caches the task, so the re-open's query has data.
    const first = openDrawer()
    await screen.findByText('Keep this description readable.')
    first.unmount()

    failAlways = new Set(['/tasks/t_example'])
    openDrawer()
    await waitFor(() => expect(taskReads()).toEqual(['foreground', 'foreground']))
    // Its read failed: the fetch waits out its retry delay.
    await waitFor(() => expect(taskQuery()?.state.fetchFailureCount).toBe(1))

    // A socket invalidation in the retry delay cancels that fetch and starts a new one (cancelRefetch). The new fetch's
    // first read is a poll: it must not pass for a retry of the cancelled fetch. (Its own retry waits out the long delay,
    // so the invalidation is not awaited.)
    act(() => {
      void client.invalidateQueries({ queryKey: ['kanban'] })
    })
    await waitFor(() => expect(taskReads()).toEqual(['foreground', 'foreground', undefined]))
  })

  it('sends a foreground read when a task is re-opened while its cache is still fresh', async () => {
    detail = { ...legacyDetail, attachments: [] }
    // The shared client's staleTime (60 s): without a mount refetch a warm re-open sends nothing, and its first
    // request is the task query's interval refetch 30 s later.
    client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 60_000 } } })

    const taskReads = () =>
      rest.mock.calls
        .filter(([path, options]) => path === '/tasks/t_example' && !options?.method)
        .map(([, options]) => options?.priority)

    const first = openDrawer()
    await waitFor(() => expect(taskReads()).toEqual(['foreground']))
    first.unmount()
    openDrawer()
    await waitFor(() => expect(taskReads()).toEqual(['foreground', 'foreground']))
  })

  it('is a modal dialog named by the task title that Esc dismisses', async () => {
    detail = { ...legacyDetail, attachments: [] }
    const onClose = vi.fn()
    render(
      <QueryClientProvider client={client}>
        <TaskDrawer columns={['todo', 'ready', 'done']} id="t_example" onClose={onClose} onOpen={vi.fn()} />
      </QueryClientProvider>
    )

    const dialog = await screen.findByRole('dialog', { name: legacyDetail.task.title })
    fireEvent.keyDown(dialog, { key: 'Escape' })
    expect(onClose).toHaveBeenCalledOnce()
  })

  it('posts a comment from the named icon action in the field', async () => {
    detail = { ...legacyDetail, attachments: [] }
    openDrawer()

    const send = await screen.findByRole('button', { name: en.comment })
    expect((send as HTMLButtonElement).disabled).toBe(true)

    fireEvent.change(screen.getByPlaceholderText(en.addComment), { target: { value: 'looks good' } })
    fireEvent.click(send)

    await waitFor(() =>
      expect(rest).toHaveBeenCalledWith(
        expect.stringMatching(/^\/tasks\/t_example\/comments/),
        expect.objectContaining({ method: 'POST', body: expect.objectContaining({ body: 'looks good' }) })
      )
    )
  })

  it('shows the workspace path as its own value, not prefixed with the raw kind', async () => {
    const path = '/Users/example/.hermes/kanban/workspaces/a_very_long_directory_name_that_must_wrap'
    detail = {
      ...legacyDetail,
      attachments: [],
      task: { ...legacyDetail.task, workspace_kind: 'dir', workspace_path: path }
    }
    openDrawer()

    expect(await screen.findByText(path)).toBeTruthy()
    expect(screen.queryByText(/dir:/)).toBeNull()
  })

  it('renders description and comments as markdown, not raw source', async () => {
    detail = {
      ...legacyDetail,
      attachments: [],
      task: { ...legacyDetail.task, body: '**Goal:** ship it' },
      comments: [{ id: 1, author: 'test', body: 'run `npm test`', created_at: 0 }]
    }
    openDrawer()

    // Formatted runs become their own nodes; the raw markers are gone.
    expect(await screen.findByText('Goal:')).toBeTruthy()
    expect(screen.getByText('npm test')).toBeTruthy()
    expect(screen.queryByText(/\*\*|`/)).toBeNull()
  })

  it('does not repeat the active feed tab as a heading above the tab strip', async () => {
    detail = {
      ...legacyDetail,
      attachments: [],
      events: [{ id: 1, kind: 'created', payload: null, created_at: 0 }]
    }
    openDrawer()

    const commentsLabel = en.comments(legacyDetail.comments.length)
    expect(await screen.findByRole('button', { name: commentsLabel, pressed: true })).toBeTruthy()
    expect(screen.getAllByText(commentsLabel)).toHaveLength(1)
  })
})

describe('dependency chips resolve titles', () => {
  const linkedDetail = {
    ...legacyDetail,
    attachments: [] as [],
    links: { parents: ['t_parent'], children: ['t_child'] },
    link_tasks: [
      { id: 't_parent', title: 'Parent title', status: 'todo' },
      { id: 't_child', title: 'Child title', status: 'running' }
    ]
  }

  it('renders linked task titles, not raw ids, and opens on click', async () => {
    detail = linkedDetail
    const onOpen = vi.fn()
    render(
      <QueryClientProvider client={client}>
        <TaskDrawer columns={['todo', 'ready', 'done']} id="t_example" onClose={vi.fn()} onOpen={onOpen} />
      </QueryClientProvider>
    )

    expect(await screen.findByRole('heading', { name: legacyDetail.task.title })).toBeTruthy()
    expect(screen.getByText('Parent title')).toBeTruthy()
    expect(screen.getByText('Child title')).toBeTruthy()
    expect(screen.queryByText('parent')).toBeNull()

    fireEvent.click(screen.getByText('Parent title'))
    expect(onOpen).toHaveBeenCalledWith('t_parent')
  })

  it('falls back to short ids when the backend omits link_tasks', async () => {
    const { link_tasks: _omit, ...withoutTitles } = linkedDetail
    detail = withoutTitles
    render(
      <QueryClientProvider client={client}>
        <TaskDrawer columns={['todo', 'ready', 'done']} id="t_example" onClose={vi.fn()} onOpen={vi.fn()} />
      </QueryClientProvider>
    )

    expect(await screen.findByText('parent')).toBeTruthy()
    expect(screen.getByText('child')).toBeTruthy()
  })
})

// #124391: block_kind / block_recurrences / consecutive_failures /
// last_failure_error arrive on every payload — the drawer must show them,
// and a blocked task's diagnostic unblock action must PATCH the task ready.
describe('blocked task detail', () => {
  const blockedDetail = {
    ...legacyDetail,
    attachments: [] as [],
    task: {
      ...legacyDetail.task,
      status: 'blocked',
      block_kind: 'needs_input',
      block_recurrences: 2,
      consecutive_failures: 3,
      last_failure_error: 'RuntimeError: boom',
      diagnostics: [
        {
          kind: 'stuck_in_blocked',
          severity: 'warning',
          title: 'Parked in blocked',
          detail: 'This task has been blocked for a while.',
          actions: [{ kind: 'unblock', label: 'Unblock task' }],
          count: 1,
          last_seen_at: 0,
          data: {}
        }
      ]
    }
  }

  it('renders the block kind, recurrences, failures and last error the API returns', async () => {
    detail = blockedDetail
    openDrawer()

    expect(await screen.findByText('needs_input')).toBeTruthy()
    expect(screen.getByText('×2')).toBeTruthy()
    expect(screen.getByText('3')).toBeTruthy()
    expect(screen.getByText('RuntimeError: boom')).toBeTruthy()
  })

  it('hides block detail on legacy payloads and recovered tasks', async () => {
    // Legacy payload: none of the four fields.
    detail = { ...legacyDetail, attachments: [] }
    openDrawer()
    await screen.findByRole('heading', { name: legacyDetail.task.title })
    expect(screen.queryByText(en.blockReason)).toBeNull()
    expect(screen.queryByText(en.consecutiveFailures)).toBeNull()
    expect(screen.queryByText(en.lastFailureError)).toBeNull()
    cleanup()
  })

  it('does not present a retained block kind as current after recovery', async () => {
    // block_kind is retained across unblock — present but the task is no
    // longer blocked, so it must not read as a current block reason.
    detail = {
      ...blockedDetail,
      task: { ...blockedDetail.task, status: 'todo', consecutive_failures: 0, last_failure_error: null }
    }
    openDrawer()
    await screen.findByRole('heading', { name: blockedDetail.task.title })
    expect(screen.queryByText(en.blockReason)).toBeNull()
    expect(screen.queryByText('needs_input')).toBeNull()
  })

  it('fires the diagnostic unblock action as a PATCH to ready', async () => {
    detail = blockedDetail
    openDrawer()

    fireEvent.click(await screen.findByRole('button', { name: 'Unblock task' }))

    await waitFor(() =>
      expect(rest).toHaveBeenCalledWith(
        '/tasks/t_example',
        expect.objectContaining({ method: 'PATCH', body: { status: 'ready' } })
      )
    )
  })

  it('always renders Release and Archive buttons for blocked/triage/scheduled tasks', async () => {
    for (const status of ['blocked', 'triage', 'scheduled'] as const) {
      detail = {
        ...blockedDetail,
        task: { ...blockedDetail.task, status }
      }
      openDrawer()
      const releaseBtn = await screen.findByRole('button', { name: 'Release' })
      const archiveBtn = await screen.findByRole('button', { name: 'Archive' })
      fireEvent.click(releaseBtn)
      await waitFor(() =>
        expect(rest).toHaveBeenCalledWith(
          '/tasks/t_example/release',
          expect.objectContaining({ method: 'POST', body: { force: true } })
        )
      )
      fireEvent.click(archiveBtn)
      await waitFor(() =>
        expect(rest).toHaveBeenCalledWith(
          '/tasks/t_example',
          expect.objectContaining({ method: 'PATCH', body: { status: 'archived' } })
        )
      )
      cleanup()
    }
  })
})
