import fs from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'

import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { readPluginModuleSource } from './plugin-module-source'

let temporary: string
let root: string

beforeEach(async () => {
  temporary = await fs.mkdtemp(path.join(os.tmpdir(), 'hermes-plugin-module-'))
  root = path.join(temporary, 'plugin')
  await fs.mkdir(path.join(root, 'lib'), { recursive: true })
  await fs.writeFile(path.join(root, 'lib', 'value.mjs'), 'export const value = 42')
  await fs.writeFile(path.join(temporary, 'outside.js'), 'export const outside = true')
})

afterEach(async () => {
  await fs.rm(temporary, { recursive: true, force: true })
})

describe('native plugin module filesystem boundary', () => {
  it('reads a nested sibling and allows the plugin root itself to be linked', async () => {
    const link = path.join(temporary, 'linked-plugin')
    await fs.symlink(root, link, 'junction')
    const result = await readPluginModuleSource(link, path.join(link, 'lib', 'value.mjs'))
    expect(result.text).toBe('export const value = 42')
    expect(result.truncated).toBe(false)
  })

  it('rejects a sibling symlink escaping the plugin root', async () => {
    const file = path.join(root, 'escape.js')
    await fs.symlink(path.join(temporary, 'outside.js'), file)
    await expect(readPluginModuleSource(root, file)).rejects.toThrow('outside its plugin root')
  })

  it('rejects a linked directory escaping the plugin root', async () => {
    const outside = path.join(temporary, 'outside')
    await fs.mkdir(outside)
    await fs.writeFile(path.join(outside, 'value.js'), 'export default 1')
    await fs.symlink(outside, path.join(root, 'linked'), 'junction')
    await expect(readPluginModuleSource(root, path.join(root, 'linked', 'value.js'))).rejects.toThrow(
      'outside its plugin root'
    )
  })

  it('allows a symlink whose resolved target remains inside the root', async () => {
    const file = path.join(root, 'internal.js')
    await fs.symlink(path.join(root, 'lib', 'value.mjs'), file)
    expect((await readPluginModuleSource(root, file)).text).toBe('export const value = 42')
  })

  it('rejects lexical escapes, prefix collisions and non-JavaScript files', async () => {
    for (const file of [
      path.join(root, '..', 'outside.js'),
      `${root}-other/value.js`,
      path.join(root, 'secret.json')
    ]) {
      await expect(readPluginModuleSource(root, file)).rejects.toThrow('inside its plugin root')
    }
  })

  it('rejects invalid IPC argument shapes', async () => {
    await expect(readPluginModuleSource(null, {})).rejects.toThrow('absolute root and file')
    await expect(readPluginModuleSource('relative', 'value.js')).rejects.toThrow('absolute root and file')
  })
})
