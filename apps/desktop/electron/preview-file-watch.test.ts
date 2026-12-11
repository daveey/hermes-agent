/**
 * Unit tests for owner-routed preview/plugin file-watch delivery (#108189).
 * Secondary windows filter by their own watch id, so events must land on the
 * registering WebContents — never the primary alone.
 */

import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

import { describe, test } from 'vitest'

import { resolveReadableFileForIpc } from './hardening'
import {
  matchesPreviewWatchFilename,
  onPreviewWatchOwnerDestroyed,
  PREVIEW_FILE_CHANGED_CHANNEL,
  type PreviewFileChangedPayload,
  type PreviewWatchOwner,
  resolvePreviewDirectoryWatchTarget,
  resolvePreviewFileWatchTarget,
  sendPreviewFileChangedToOwner
} from './preview-file-watch'
import { guardedWatch, type WatchListener } from './watch-storm-breaker'

function makeOwner(): PreviewWatchOwner & {
  sends: Array<{ channel: string; payload: unknown }>
  destroy: () => void
  emitDestroyed: () => void
} {
  const sends: Array<{ channel: string; payload: unknown }> = []
  let destroyed = false
  const destroyedListeners = new Set<() => void>()

  return {
    sends,
    isDestroyed: () => destroyed,
    destroy() {
      destroyed = true
    },
    emitDestroyed() {
      for (const listener of destroyedListeners) {
        listener()
      }
    },
    once(event: 'destroyed', listener: () => void) {
      destroyedListeners.add(listener)

      return this
    },
    removeListener(event: 'destroyed', listener: () => void) {
      destroyedListeners.delete(listener)
    },
    send(channel: string, payload: unknown) {
      sends.push({ channel, payload })
    }
  }
}

const payload: PreviewFileChangedPayload = {
  id: 'watch-secondary',
  path: '/tmp/plugin.js',
  url: 'file:///tmp/plugin.js'
}

describe('sendPreviewFileChangedToOwner', () => {
  test('delivers to the owning WebContents, not a different window', () => {
    const owner = makeOwner()
    const other = makeOwner()

    assert.equal(sendPreviewFileChangedToOwner(owner, payload), true)
    assert.deepEqual(owner.sends, [{ channel: PREVIEW_FILE_CHANGED_CHANNEL, payload }])
    assert.deepEqual(other.sends, [])
  })

  test('tears the watch down when the owner is destroyed', () => {
    const owner = makeOwner()
    owner.destroy()
    let tornDown = false

    assert.equal(
      sendPreviewFileChangedToOwner(owner, payload, () => {
        tornDown = true
      }),
      false
    )
    assert.equal(tornDown, true)
    assert.deepEqual(owner.sends, [])
  })

  test('tears the watch down when the owner is missing', () => {
    let tornDown = false

    assert.equal(
      sendPreviewFileChangedToOwner(null, payload, () => {
        tornDown = true
      }),
      false
    )
    assert.equal(tornDown, true)
  })
})

describe('onPreviewWatchOwnerDestroyed', () => {
  test('runs the teardown the moment the owner window is destroyed', () => {
    const owner = makeOwner()
    let tornDown = 0

    onPreviewWatchOwnerDestroyed(owner, () => {
      tornDown += 1
    })

    // No teardown before the window dies, exactly one at destruction.
    assert.equal(tornDown, 0)
    owner.emitDestroyed()
    assert.equal(tornDown, 1)
  })

  test('an explicit watch close detaches the destroyed listener', () => {
    const owner = makeOwner()
    let tornDown = 0

    const off = onPreviewWatchOwnerDestroyed(owner, () => {
      tornDown += 1
    })

    off()
    owner.emitDestroyed()

    // The watch's own close() must not leave a stale teardown armed — and
    // must not resurrect a second one through the same listener.
    assert.equal(tornDown, 0)
  })

  test('tolerates a missing owner without exploding', () => {
    const off = onPreviewWatchOwnerDestroyed(null, () => {})

    assert.equal(off(), undefined)
  })
})

describe('resolvePreviewFileWatchTarget and matchesPreviewWatchFilename', () => {
  test('watches the real target directory for a symlinked plugin folder while preserving logical path', () => {
    const resolvedPath = '/Users/daveey/.hermes/desktop-plugins/inbox/plugin.js'
    const realPath = '/Users/daveey/code/hermes-mods/desktop-plugins/inbox/plugin.js'

    const target = resolvePreviewFileWatchTarget({ realPath, resolvedPath })

    assert.equal(target.logicalPath, resolvedPath)
    assert.equal(target.realPath, realPath)
    assert.equal(target.watchDir, '/Users/daveey/code/hermes-mods/desktop-plugins/inbox')
    assert.deepEqual([...target.targetNames], ['plugin.js'])
    assert.equal(matchesPreviewWatchFilename('plugin.js', target.targetNames), true)
    assert.equal(matchesPreviewWatchFilename('other.js', target.targetNames), false)
  })

  test('matches both symlink basename and real target basename while rejecting unrelated files', () => {
    const resolvedPath = '/Users/daveey/.hermes/desktop-plugins/custom/foo.js'
    const realPath = '/Users/daveey/code/hermes-mods/desktop-plugins/custom/bar.js'

    const target = resolvePreviewFileWatchTarget({ realPath, resolvedPath })

    assert.equal(target.logicalPath, resolvedPath)
    assert.equal(target.watchDir, '/Users/daveey/code/hermes-mods/desktop-plugins/custom')
    assert.equal(matchesPreviewWatchFilename('bar.js', target.targetNames), true)
    assert.equal(matchesPreviewWatchFilename('foo.js', target.targetNames), true)
    assert.equal(matchesPreviewWatchFilename(Buffer.from('bar.js'), target.targetNames), true)
    assert.equal(matchesPreviewWatchFilename('nested/bar.js', target.targetNames), true)
    assert.equal(matchesPreviewWatchFilename(null, target.targetNames), true)
    assert.equal(matchesPreviewWatchFilename(undefined, target.targetNames), true)
    assert.equal(matchesPreviewWatchFilename('', target.targetNames), true)
    assert.equal(matchesPreviewWatchFilename('other.js', target.targetNames), false)
  })

  test('watches the real directory on disk for a symlinked plugin folder while emitting the logical IPC path', async () => {
    const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-preview-watch-'))

    try {
      const realPluginDir = path.join(tmpRoot, 'code', 'hermes-mods', 'desktop-plugins', 'inbox')
      const logicalPluginsRoot = path.join(tmpRoot, '.hermes', 'desktop-plugins')
      const logicalPluginDir = path.join(logicalPluginsRoot, 'inbox')

      fs.mkdirSync(realPluginDir, { recursive: true })
      fs.mkdirSync(logicalPluginsRoot, { recursive: true })
      fs.writeFileSync(path.join(realPluginDir, 'plugin.js'), 'export default 1\n', 'utf8')
      fs.symlinkSync(realPluginDir, logicalPluginDir, process.platform === 'win32' ? 'junction' : 'dir')

      const logicalPluginFile = path.join(logicalPluginDir, 'plugin.js')
      const resolvedFile = await resolveReadableFileForIpc(logicalPluginFile, { purpose: 'Preview file' })
      const target = resolvePreviewFileWatchTarget(resolvedFile)

      assert.equal(target.logicalPath, logicalPluginFile)
      assert.equal(target.watchDir, fs.realpathSync(realPluginDir))
      assert.notEqual(target.watchDir, logicalPluginDir)

      const owner = makeOwner()
      const watchId = 'watch-symlink-plugin'
      let watchedDir: null | string = null
      let watchListener: null | WatchListener = null

      const emit = () => {
        sendPreviewFileChangedToOwner(owner, {
          id: watchId,
          path: target.logicalPath,
          url: pathToFileURL(target.logicalPath).toString()
        })
      }

      const watcher = guardedWatch({
        onEvent: (_eventType, filename) => {
          if (!matchesPreviewWatchFilename(filename, target.targetNames)) {
            return
          }

          emit()
        },
        onPollChange: emit,
        platform: 'darwin',
        snapshot: () => {
          const stat = fs.statSync(target.logicalPath)

          return `${stat.mtimeMs}:${stat.size}`
        },
        watch: listener => {
          watchedDir = target.watchDir
          watchListener = listener

          return { close() {} }
        }
      })

      try {
        assert.equal(watchedDir, fs.realpathSync(realPluginDir))

        // Unrelated sibling writes in the real target folder must be ignored.
        fs.writeFileSync(path.join(realPluginDir, 'other.js'), 'ignore me\n', 'utf8')
        watchListener?.('change', 'other.js')
        assert.deepEqual(owner.sends, [])

        // Editing the real target file delivers the logical symlink path + file:// URL to the owner.
        fs.writeFileSync(path.join(realPluginDir, 'plugin.js'), 'export default 22\n', 'utf8')
        watchListener?.('change', 'plugin.js')

        assert.deepEqual(owner.sends, [
          {
            channel: PREVIEW_FILE_CHANGED_CHANNEL,
            payload: {
              id: watchId,
              path: logicalPluginFile,
              url: pathToFileURL(logicalPluginFile).toString()
            }
          }
        ])
      } finally {
        watcher.close()
      }
    } finally {
      fs.rmSync(tmpRoot, { force: true, recursive: true })
    }
  })

  test('a real sibling edit in a symlinked checkout emits its logical watch id without editing plugin.js', async () => {
    const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-sibling-watch-'))
    let watcher: fs.FSWatcher | undefined
    let timer: ReturnType<typeof setTimeout> | undefined

    try {
      const realDir = path.join(tmpRoot, 'checkout')
      const logicalDir = path.join(tmpRoot, 'plugin-link')
      fs.mkdirSync(realDir)
      const entry = path.join(realDir, 'plugin.js')
      fs.writeFileSync(entry, "import './series.js'\n")
      fs.writeFileSync(path.join(realDir, 'series.js'), 'export const value = 1\n')
      fs.symlinkSync(realDir, logicalDir, process.platform === 'win32' ? 'junction' : 'dir')
      const before = fs.statSync(entry)
      const logicalFile = path.join(logicalDir, 'series.js')

      const target = resolvePreviewFileWatchTarget(
        await resolveReadableFileForIpc(logicalFile, { purpose: 'Preview file' })
      )

      const owner = makeOwner()

      const changed = new Promise<void>((resolve, reject) => {
        timer = setTimeout(() => reject(new Error('sibling watch did not fire')), 5000)
        watcher = fs.watch(target.watchDir, (_event, filename) => {
          if (!matchesPreviewWatchFilename(filename, target.targetNames)) {
            return
          }

          sendPreviewFileChangedToOwner(owner, {
            id: 'series-watch',
            path: target.logicalPath,
            url: pathToFileURL(target.logicalPath).toString()
          })
          resolve()
        })
      })

      fs.writeFileSync(path.join(realDir, 'series.js'), 'export const value = 2\n')
      await changed
      assert.deepEqual(owner.sends[0].payload, {
        id: 'series-watch',
        path: logicalFile,
        url: pathToFileURL(logicalFile).toString()
      })
      assert.equal(fs.readFileSync(entry, 'utf8'), "import './series.js'\n")
      assert.equal(fs.statSync(entry).mtimeMs, before.mtimeMs)
    } finally {
      clearTimeout(timer)
      watcher?.close()
      fs.rmSync(tmpRoot, { force: true, recursive: true })
    }
  })

  test('resolves a symlinked file target on disk to its real directory and both basenames', async () => {
    const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-preview-file-link-'))

    try {
      const realDir = path.join(tmpRoot, 'real')
      const linkDir = path.join(tmpRoot, 'links')
      const realFile = path.join(realDir, 'bar.js')
      const linkFile = path.join(linkDir, 'foo.js')

      fs.mkdirSync(realDir, { recursive: true })
      fs.mkdirSync(linkDir, { recursive: true })
      fs.writeFileSync(realFile, 'console.log("hi")\n', 'utf8')

      try {
        fs.symlinkSync(realFile, linkFile, 'file')
      } catch (error) {
        if (process.platform === 'win32' && (error as NodeJS.ErrnoException).code === 'EPERM') {
          return
        }

        throw error
      }

      const resolvedFile = await resolveReadableFileForIpc(linkFile, { purpose: 'Preview file' })
      const target = resolvePreviewFileWatchTarget(resolvedFile)

      assert.equal(target.logicalPath, linkFile)
      assert.equal(target.watchDir, fs.realpathSync(realDir))
      assert.equal(matchesPreviewWatchFilename('bar.js', target.targetNames), true)
      assert.equal(matchesPreviewWatchFilename('foo.js', target.targetNames), true)
      assert.equal(matchesPreviewWatchFilename('other.js', target.targetNames), false)
    } finally {
      fs.rmSync(tmpRoot, { force: true, recursive: true })
    }
  })
})

describe('resolvePreviewDirectoryWatchTarget', () => {
  test('resolves a symlinked directory via realpathSync while preserving logicalPath for IPC', () => {
    const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-dir-watch-'))

    try {
      const realPluginsDir = path.join(tmpRoot, 'code', 'hermes-mods', 'desktop-plugins')
      const logicalHermesDir = path.join(tmpRoot, '.hermes')
      const logicalPluginsDir = path.join(logicalHermesDir, 'desktop-plugins')

      fs.mkdirSync(path.join(realPluginsDir, 'inbox'), { recursive: true })
      fs.mkdirSync(logicalHermesDir, { recursive: true })
      fs.symlinkSync(realPluginsDir, logicalPluginsDir, process.platform === 'win32' ? 'junction' : 'dir')

      const target = resolvePreviewDirectoryWatchTarget(logicalPluginsDir)

      assert.equal(target.logicalPath, logicalPluginsDir)
      assert.equal(target.realWatchDir, fs.realpathSync(realPluginsDir))
      assert.deepEqual(fs.readdirSync(target.realWatchDir), ['inbox'])

      const owner = makeOwner()
      sendPreviewFileChangedToOwner(owner, {
        id: 'dir-watch-1',
        path: target.logicalPath,
        url: pathToFileURL(target.logicalPath).toString()
      })

      assert.deepEqual(owner.sends, [
        {
          channel: PREVIEW_FILE_CHANGED_CHANNEL,
          payload: {
            id: 'dir-watch-1',
            path: logicalPluginsDir,
            url: pathToFileURL(logicalPluginsDir).toString()
          }
        }
      ])
    } finally {
      fs.rmSync(tmpRoot, { force: true, recursive: true })
    }
  })

  test('falls back to watchDir if realpathSync throws', () => {
    const watchDir = '/Users/daveey/.hermes/desktop-plugins'

    const target = resolvePreviewDirectoryWatchTarget(watchDir, () => {
      throw Object.assign(new Error('ENOENT'), { code: 'ENOENT' })
    })

    assert.equal(target.logicalPath, watchDir)
    assert.equal(target.realWatchDir, watchDir)
  })
})
