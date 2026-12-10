import fs from 'node:fs/promises'
import path from 'node:path'

import { resolveReadableFileForIpc } from './hardening'

/** Legacy entry reader retains its existing full-source contract. */
export async function readPluginEntrySource(file: unknown) {
  const { resolvedPath, stat } = await resolveReadableFileForIpc(file, {
    maxBytes: 16 * 1024 * 1024,
    purpose: 'Plugin source'
  })

  return { byteSize: stat.size, path: resolvedPath, text: await fs.readFile(resolvedPath, 'utf8'), truncated: false }
}

/** Native sibling reader: lexical normalization alone cannot contain symlinks.
 * Resolve the plugin root too, so a deliberately linked plugin folder works. */
export async function readPluginModuleSource(root: unknown, file: unknown) {
  if (typeof root !== 'string' || typeof file !== 'string' || !path.isAbsolute(root) || !path.isAbsolute(file)) {
    throw new Error('Plugin module requires absolute root and file paths')
  }

  const inside = (base: string, target: string) => {
    const relative = path.relative(base, target)

    return relative !== '' && relative !== '..' && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative)
  }

  if (!inside(root, file) || !/\.(?:js|mjs)$/.test(file)) {
    throw new Error('Plugin module must be JavaScript inside its plugin root')
  }

  const realRoot = await fs.realpath(root)

  const { realPath, stat } = await resolveReadableFileForIpc(file, {
    maxBytes: 16 * 1024 * 1024,
    purpose: 'Plugin module'
  })

  if (!inside(realRoot, realPath)) {
    throw new Error('Plugin module resolves outside its plugin root')
  }

  return { byteSize: stat.size, path: realPath, text: await fs.readFile(realPath, 'utf8'), truncated: false }
}
