/** Plugin-local, acyclic static ESM graphs. Nothing is evaluated until every
 * dependency has been read and checked; no source URL is ever imported directly. */
export interface ModuleImport {
  specifier: string
  dynamic: boolean
}

/** Resolve relative JS modules without URL decoding or filesystem normalization.
 * The caller's root is the plugin folder, not the desktop-plugins collection. */
export function resolvePluginModule(importer: string, specifier: string): string {
  if (
    !/^(?:\.\/|\.\.\/)/.test(specifier) ||
    /[\\%?#:]/.test(specifier) ||
    [...specifier].some(char => char.charCodeAt(0) <= 32 || char.charCodeAt(0) === 127)
  ) {
    throw new Error(`unsupported import: ${specifier}`)
  }

  const parts = importer.split('/').slice(0, -1)

  for (const part of specifier.split('/')) {
    if (part === '..') {
      if (!parts.length) {
        throw new Error(`module import escapes plugin folder: ${specifier}`)
      }

      parts.pop()
    } else if (part !== '.') {
      if (!part || part.startsWith('.')) {
        throw new Error(`unsupported module path: ${specifier}`)
      }

      parts.push(part)
    }
  }

  const path = parts.join('/')

  if (!/\.(?:js|mjs)$/.test(path)) {
    throw new Error(`plugin modules must be .js or .mjs: ${specifier}`)
  }

  return path
}

export async function createPluginModuleGraph(
  source: string,
  read: ((path: string) => Promise<string>) | undefined,
  imports: (source: string) => ModuleImport[],
  rewrite: (source: string, siblings: Record<string, string>) => string
): Promise<{ url: string; dispose: () => void }> {
  const urls = new Map<string, string>()
  const visiting = new Set<string>()
  let bytes = 0
  let modules = 0
  const dispose = () => urls.forEach(url => URL.revokeObjectURL(url))

  const visit = async (path: string, text?: string): Promise<string> => {
    const cached = urls.get(path)

    if (cached) {
      return cached
    }

    if (visiting.has(path)) {
      throw new Error(`cyclic plugin module import: ${path}`)
    }

    visiting.add(path)
    modules += 1

    if (modules > 128) {
      throw new Error('plugin module graph exceeds 128 files')
    }

    const content = text ?? (await read!(path))

    bytes += new TextEncoder().encode(content).byteLength

    if (bytes > 16 * 1024 * 1024) {
      throw new Error('plugin module graph exceeds 16 MiB')
    }

    const siblings: Record<string, string> = Object.create(null)

    for (const { specifier, dynamic } of imports(content)) {
      if (!read || dynamic) {
        throw new Error(`unsupported import: ${specifier} — sibling modules require static imports from disk`)
      }

      const dependency = resolvePluginModule(path, specifier)

      siblings[specifier] = await visit(dependency)
    }

    const url = URL.createObjectURL(new Blob([rewrite(content, siblings)], { type: 'text/javascript' }))

    urls.set(path, url)
    visiting.delete(path)

    return url
  }

  try {
    return { url: await visit('plugin.js', source), dispose }
  } catch (error) {
    dispose()
    throw error
  }
}
