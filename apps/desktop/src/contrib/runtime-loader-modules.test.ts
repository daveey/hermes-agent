import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $pluginRecords } from './plugins-store'
import { discoverRuntimePlugins, loadRuntimePlugin, unloadRuntimePlugin, watchRuntimePlugins } from './runtime-loader'
import { routeBlobImportsToDataUrls } from './runtime-loader.test-helpers'
import { createPluginModuleGraph, resolvePluginModule } from './runtime-module-graph'

const root = '/local/desktop-plugins/modules'
let restore: () => void
const read = vi.fn()

beforeEach(() => {
  restore = routeBlobImportsToDataUrls()
  read.mockReset()
  vi.stubGlobal('window', {
    ...window,
    hermesDesktop: {
      readPluginModule: (pluginRoot: string, file: string) => {
        expect(pluginRoot).toBe(root)

        return read(file)
      }
    }
  })
})

afterEach(() => {
  unloadRuntimePlugin('modules')
  restore()
  vi.unstubAllGlobals()
  delete (globalThis as Record<string, unknown>).__moduleProof
})

describe('disk sibling module graphs', () => {
  it('hot-reloads a sibling edit without touching plugin.js, refreshes graph watches and revokes old URLs', async () => {
    const proof: unknown[] = []

    ;(globalThis as Record<string, unknown>).__moduleProof = proof

    const source = `import { value } from './series.js';
      export default { id: 'modules', register(ctx) { globalThis.__moduleProof.push(value);
        ctx.onDispose(() => globalThis.__moduleProof.push('disposed')) } }`

    const files: Record<string, string> = {
      'series.js': "export { value } from './lib/value.mjs'",
      'lib/value.mjs': 'export const value = 1'
    }

    let changed: (event: { id: string }) => void = () => {}
    let present = true
    const watches = new Map<string, string>()

    const watchPreviewFile = vi.fn(async (file: string) => {
      const id = `file-${watches.size}`
      watches.set(id, file)

      return { id }
    })

    const stop = vi.fn(async () => true)
    const readSource = vi.fn(async () => ({ text: source }))
    Object.assign(window.hermesDesktop!, {
      desktopPluginsRoot: async () => '/local/desktop-plugins',
      readDir: async (dir: string) => ({
        entries:
          dir === '/local/desktop-plugins'
            ? present
              ? [{ name: 'modules', path: root, isDirectory: true }]
              : []
            : [{ name: 'plugin.js', path: `${root}/plugin.js`, isDirectory: false }]
      }),
      readPluginSource: readSource,
      watchPreviewFile,
      stopPreviewFileWatch: stop,
      watchDirectory: async () => ({ id: 'root-watch' }),
      onPreviewFileChanged: (listener: typeof changed) => {
        changed = listener
      }
    })
    read.mockImplementation(async (file: string) => ({ text: files[file.slice(root.length + 1)] }))

    try {
      watchRuntimePlugins()
      await vi.waitFor(() => expect(proof).toEqual([1]))
      await vi.waitFor(() => expect(watchPreviewFile).toHaveBeenCalledWith(`${root}/series.js`))
      expect(watchPreviewFile).toHaveBeenCalledWith(`${root}/lib/value.mjs`)

      const oldUrls = vi
        .mocked(URL.createObjectURL)
        .mock.results.slice(-3)
        .map(result => result.value)

      const seriesWatch = [...watches].find(([, file]) => file === `${root}/series.js`)![0]
      files['series.js'] = 'export const value = 2'
      changed({ id: seriesWatch })
      changed({ id: seriesWatch })
      await vi.waitFor(() => expect(proof).toEqual([1, 'disposed', 2]))
      expect(readSource).toHaveBeenCalledTimes(2)

      for (const url of oldUrls) {
        expect(URL.revokeObjectURL).toHaveBeenCalledWith(url)
      }

      await vi.waitFor(() =>
        expect(stop).toHaveBeenCalledWith([...watches].find(([, file]) => file === `${root}/lib/value.mjs`)![0])
      )

      // Unchanged watches survive reload: stopping one would cancel a native
      // debounce already queued for an edit made during evaluation.
      expect(stop).not.toHaveBeenCalledWith(seriesWatch)
      files['series.js'] = 'this is invalid javascript'
      changed({ id: seriesWatch })
      await vi.waitFor(() => expect(proof).toEqual([1, 'disposed', 2, 'disposed']))
      files['series.js'] = 'export const value = 3'
      changed({ id: seriesWatch })
      await vi.waitFor(() => expect(proof).toEqual([1, 'disposed', 2, 'disposed', 3]))

      // Retirement while a sibling read is in flight cannot resurrect either
      // the registration or its watches after that read settles.
      let release!: (value: { text: string }) => void

      const held = new Promise<{ text: string }>(resolve => {
        release = resolve
      })

      read.mockImplementationOnce(() => held)
      const readsBefore = read.mock.calls.length
      changed({ id: seriesWatch })
      await vi.waitFor(() => expect(read).toHaveBeenCalledTimes(readsBefore + 1))
      present = false
      await discoverRuntimePlugins()
      const revokedBefore = vi.mocked(URL.revokeObjectURL).mock.calls.length
      release({ text: 'export const value = 4' })
      await vi.waitFor(() => expect(URL.revokeObjectURL).toHaveBeenCalledTimes(revokedBefore + 2))
      expect(proof).toEqual([1, 'disposed', 2, 'disposed', 3, 'disposed'])
      expect($pluginRecords.get().modules).toBeUndefined()
    } finally {
      present = false
      await discoverRuntimePlugins()
    }

    for (const id of watches.keys()) {
      expect(stop).toHaveBeenCalledWith(id)
    }
  })

  it.each([false, true])('recovers a missing nested module and upgrades ancestor watches (throws=%s)', async throws => {
    vi.resetModules()
    vi.unstubAllGlobals()
    const { watchRuntimePlugins, discoverRuntimePlugins } = await import('./runtime-loader')
    restore()
    restore = routeBlobImportsToDataUrls()
    vi.stubGlobal('window', {
      ...window,
      hermesDesktop: { readPluginModule: (_root: string, file: string) => read(file) }
    })

    const proof: unknown[] = []

    ;(globalThis as Record<string, unknown>).__moduleProof = proof
    let present = true
    let directoryExists = false
    let moduleExists = false

    let changed: (event: { id: string }) => void = () => {}
    const stop = vi.fn(async () => true)

    const watchFile = vi.fn(async (file: string) =>
      file.endsWith('/plugin.js') || moduleExists
        ? { id: file }
        : { ok: false as const, error: 'not_found' as const, message: 'missing' }
    )

    const watchDirectory = vi.fn(async (dir: string) => {
      if (dir === `${root}/lib` && !directoryExists) {
        if (throws) {
          throw new Error('missing directory')
        }

        return { ok: false as const, error: 'not_found' as const, message: 'missing' }
      }

      return { id: `dir:${dir}` }
    })

    Object.assign(window.hermesDesktop!, {
      desktopPluginsRoot: async () => '/local/desktop-plugins',
      readDir: async (dir: string) => ({
        entries:
          dir === '/local/desktop-plugins'
            ? present
              ? [{ name: 'modules', path: root, isDirectory: true }]
              : []
            : [{ name: 'plugin.js', path: `${root}/plugin.js`, isDirectory: false }]
      }),
      readPluginSource: async () => ({
        text: `import { value } from './lib/series.js';
        export default { id: 'modules', register() { globalThis.__moduleProof.push(value) } }`
      }),
      watchPreviewFile: watchFile,
      watchDirectory,
      stopPreviewFileWatch: stop,
      onPreviewFileChanged: (listener: typeof changed) => {
        changed = listener
      }
    })
    read.mockImplementation(async () => {
      if (!moduleExists) {
        throw new Error('missing module')
      }

      return { text: 'export const value = 42' }
    })

    try {
      watchRuntimePlugins()
      await vi.waitFor(() => expect(watchDirectory).toHaveBeenCalledWith(root))
      expect(watchDirectory).toHaveBeenCalledWith(`${root}/lib`)
      directoryExists = true
      changed({ id: `dir:${root}` })
      await vi.waitFor(() => expect(stop).toHaveBeenCalledWith(`dir:${root}`))
      await vi.waitFor(() => expect(watchDirectory.mock.results).toHaveLength(4))
      moduleExists = true
      changed({ id: `dir:${root}/lib` })
      await vi.waitFor(() => expect(proof).toEqual([42]))
      await vi.waitFor(() => expect(stop).toHaveBeenCalledWith(`dir:${root}/lib`))
      expect(watchFile).toHaveBeenCalledWith(`${root}/lib/series.js`)
    } finally {
      present = false
      await discoverRuntimePlugins()
    }
  })

  it.each([false, true])('a retired disk load cannot publish after a sibling read (failed=%s)', async failed => {
    let current = true
    const before = $pluginRecords.get().modules
    read.mockImplementation(async () => {
      current = false

      if (failed) {
        throw new Error('retired read failed')
      }

      return { text: 'export const value = 1' }
    })
    const source = `import './series.js'; export default { id: 'modules', register() { throw new Error('must not register') } }`
    expect(
      await loadRuntimePlugin(source, 'modules', {
        file: `${root}/plugin.js`,
        isCurrent: () => current
      })
    ).toBeNull()
    expect($pluginRecords.get().modules).toBe(before)
  })

  it('refuses sibling reads on older shells instead of falling back to an unconfined reader', async () => {
    vi.stubGlobal('window', { ...window, hermesDesktop: { readPluginSource: read } })
    const source = "import './value.js'; export default { id: 'modules', register() {} }"

    expect(await loadRuntimePlugin(source, 'modules', { file: `${root}/plugin.js` })).toBeNull()
    expect(read).not.toHaveBeenCalled()
    expect($pluginRecords.get().modules.error).toContain('Update Hermes Desktop')
  })
  it('evaluates static imports, side effects, nested re-exports and a shared module once; reloads fresh', async () => {
    const files: Record<string, string> = {
      'barrel.js': "export { value } from './lib/value.mjs'; export * from './shared.js'",
      'lib/value.mjs': "import { shared } from '../shared.js'; export const value = shared + 1",
      'shared.js': 'globalThis.__moduleProof.push("shared"); export const shared = 4',
      'effect.js': 'globalThis.__moduleProof.push("effect")'
    }

    const proof: unknown[] = []

    ;(globalThis as Record<string, unknown>).__moduleProof = proof
    read.mockImplementation(async (file: string) => {
      const text = files[file.slice(root.length + 1)]

      if (text === undefined) {
        throw new Error('missing module')
      }

      return { text }
    })

    const source = `import { value, shared } from './barrel.js'; import './effect.js';
      export default { id: 'modules', register() { globalThis.__moduleProof.push(value, shared) } }`

    expect(await loadRuntimePlugin(source, 'modules', { file: `${root}/plugin.js` })).toBe('modules')
    expect(proof).toEqual(['shared', 'effect', 5, 4])
    expect(read.mock.calls.filter(([file]) => file === `${root}/shared.js`)).toHaveLength(1)

    files['shared.js'] = 'globalThis.__moduleProof.push("fresh"); export const shared = 8'
    expect(await loadRuntimePlugin(source, 'modules', { file: `${root}/plugin.js` })).toBe('modules')
    expect(proof).toEqual(['shared', 'effect', 5, 4, 'fresh', 'effect', 9, 8])
  })

  it.each([
    ['parent escape', "import '../outside.js'"],
    ['URL', "export * from 'https://example.com/remote.js'"],
    ['bare package', "import 'uninstalled-package'"],
    ['encoded traversal', "import './%2e%2e/outside.js'"],
    ['dynamic sibling', "const later = () => import('./later.js')"],
    ['cycle', "import './plugin.js'"],
    ['missing file', "import './missing.js'"]
  ])('rejects a transitive %s before evaluating any module', async (_label, badImport) => {
    const proof: unknown[] = []

    ;(globalThis as Record<string, unknown>).__moduleProof = proof
    read.mockImplementation(async (file: string) => {
      if (file.endsWith('/safe.js')) {
        return { text: 'globalThis.__moduleProof.push("unsafe evaluation")' }
      }

      if (file.endsWith('/bad.js')) {
        return { text: badImport }
      }

      throw new Error('missing module')
    })
    const source = `import './safe.js'; import './bad.js'; export default { id: 'modules', register() {} }`
    expect(await loadRuntimePlugin(source, 'modules', { file: `${root}/plugin.js` })).toBeNull()
    expect(proof).toEqual([])
    expect($pluginRecords.get().modules.status).toBe('error')
    expect(URL.revokeObjectURL).toHaveBeenCalled()
    expect(read).not.toHaveBeenCalledWith(expect.stringContaining('../'))
  })

  it('bounds graph file count and cleans up already-created URLs on failure', async () => {
    const dependencies = Array.from({ length: 128 }, (_, index) => ({ specifier: `./m${index}.js`, dynamic: false }))
    await expect(
      createPluginModuleGraph(
        'entry',
        async () => 'leaf',
        text => (text === 'entry' ? dependencies : []),
        text => text
      )
    ).rejects.toThrow('128 files')
    expect(URL.createObjectURL).toHaveBeenCalledTimes(127)
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(127)
  })

  it('bounds graph bytes before creating a URL', async () => {
    await expect(
      createPluginModuleGraph(
        'x'.repeat(16 * 1024 * 1024 + 1),
        undefined,
        () => [],
        text => text
      )
    ).rejects.toThrow('16 MiB')
    expect(URL.createObjectURL).not.toHaveBeenCalled()
  })

  it('rewrites SDK imports inside sibling modules and disposes every URL after evaluation', async () => {
    read.mockResolvedValue({
      text: "import { randomUuid } from '@hermes/plugin-sdk'; export const value = typeof randomUuid"
    })
    expect(
      await loadRuntimePlugin(
        "import { value } from './sdk.js'; export default { id: 'modules', register() { if (value !== 'function') throw new Error(value) } }",
        'modules',
        { file: `${root}/plugin.js` }
      )
    ).toBe('modules')
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(2)
  })

  it('ignores import-like prose and comments in sibling modules', async () => {
    read.mockResolvedValue({
      text: `// import 'https://example.com/no.js'
      const prose = "from './not-real.js'";
      export const value = prose;`
    })
    expect(
      await loadRuntimePlugin(
        `import { value } from './copy.js';
      export default { id: 'modules', register() {} }`,
        'modules',
        { file: `${root}/plugin.js` }
      )
    ).toBe('modules')
    expect(read).toHaveBeenCalledTimes(1)
  })
})

it.each(['../../x.js', '/x.js', './a\\x.js', './x.js?q=1', './x.js#hash', './.secret.js', './x.json', './a//x.js'])(
  'rejects unsafe module path %s',
  specifier => {
    expect(() => resolvePluginModule('plugin.js', specifier)).toThrow()
  }
)
