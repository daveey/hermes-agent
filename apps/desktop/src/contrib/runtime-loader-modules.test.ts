import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $pluginRecords } from './plugins-store'
import { loadRuntimePlugin, unloadRuntimePlugin } from './runtime-loader'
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
