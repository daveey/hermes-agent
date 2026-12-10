import { randomUuid } from '@hermes/shared'
import { vi } from 'vitest'

/** The loader evaluates plugins via blob-URL `import()`, which vite's module runner can't resolve in tests:
 *  reroute it to a data: URL, which node's native ESM loader handles. Returns the restore. */
export function routeBlobImportsToDataUrls(): () => void {
  let sequence = 0
  const incarnation = randomUuid()

  const createObjectURL = vi
    .spyOn(URL, 'createObjectURL')
    .mockImplementation(
      blob =>
        `data:text/javascript;base64,${Buffer.from((blob as unknown as { parts: string[] }).parts.join('')).toString('base64')}#${incarnation}-${sequence++}`
    )

  const revokeObjectURL = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined)
  const RealBlob = globalThis.Blob
  vi.stubGlobal(
    'Blob',
    class {
      parts: string[]
      constructor(parts: string[]) {
        this.parts = parts
      }
    }
  )

  return () => {
    createObjectURL.mockRestore()
    revokeObjectURL.mockRestore()
    vi.stubGlobal('Blob', RealBlob)
  }
}
