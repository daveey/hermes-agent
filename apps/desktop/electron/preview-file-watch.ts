/**
 * Owner-routed delivery for desktop preview/plugin file watches (#108189).
 *
 * Each watch is owned by the WebContents that registered it. Change events
 * must go back to THAT renderer — secondary windows filter
 * `hermes:preview-file-changed` by their own watch id, so delivering only to
 * the main window drops the event.
 */

import fs from 'node:fs'
import path from 'node:path'

export const PREVIEW_FILE_CHANGED_CHANNEL = 'hermes:preview-file-changed'

/** The events a watch needs from the WebContents that registered it. */
export type PreviewWatchOwner = Pick<Electron.WebContents, 'isDestroyed' | 'send'> & {
  once(event: 'destroyed', listener: () => void): unknown
  removeListener(event: 'destroyed', listener: () => void): unknown
}

export type PreviewFileChangedPayload = {
  id: string
  path: string
  url: string
}

export type PreviewFileWatchTarget = {
  logicalPath: string
  realPath: string
  targetNames: Set<string>
  watchDir: string
}

export type PreviewDirectoryWatchTarget = {
  logicalPath: string
  realWatchDir: string
}

/**
 * Separate the real directory that `fs.watch` must observe from the logical
 * path the renderer subscribed to. On macOS, watching a symlinked parent folder
 * (`~/.hermes/desktop-plugins/<name>` -> `~/code/hermes-mods/desktop-plugins/<name>`)
 * never receives FSEvents when files inside the symlink target change, while
 * the renderer still keys preview/plugin reloads off `resolvedPath`.
 */
export function resolvePreviewFileWatchTarget({
  realPath,
  resolvedPath
}: {
  realPath?: null | string
  resolvedPath: string
}): PreviewFileWatchTarget {
  const effectiveRealPath = realPath || resolvedPath

  return {
    logicalPath: resolvedPath,
    realPath: effectiveRealPath,
    targetNames: new Set([path.basename(effectiveRealPath), path.basename(resolvedPath)]),
    watchDir: path.dirname(effectiveRealPath)
  }
}

/**
 * Match an `fs.watch` filename callback argument against the watched target's
 * real and logical basenames. Null/empty filenames (emitted on fallback by
 * some OS watch backends) conservatively match so callers still re-stat/emit.
 */
export function matchesPreviewWatchFilename(
  filename: Buffer | null | string | undefined,
  targetNames: ReadonlySet<string>
): boolean {
  if (filename === null || filename === undefined) {
    return true
  }

  const raw = Buffer.isBuffer(filename) ? filename.toString('utf8') : String(filename)

  if (!raw) {
    return true
  }

  const changedName = path.basename(raw)

  return !changedName || targetNames.has(changedName)
}

/**
 * Canonicalize a watched directory for `fs.watch` and `fs.readdirSync` while
 * preserving the caller's logical directory path for IPC notifications.
 */
export function resolvePreviewDirectoryWatchTarget(
  watchDir: string,
  realpathSync: (targetPath: string) => string = targetPath => fs.realpathSync(targetPath)
): PreviewDirectoryWatchTarget {
  let realWatchDir = watchDir

  try {
    realWatchDir = realpathSync(watchDir) || watchDir
  } catch {
    realWatchDir = watchDir
  }

  return {
    logicalPath: watchDir,
    realWatchDir
  }
}

/**
 * Deliver a change payload to the watch owner. Returns false when the owner
 * is missing or destroyed so callers can tear the watch down.
 */
export function sendPreviewFileChangedToOwner(
  owner: PreviewWatchOwner | null | undefined,
  payload: PreviewFileChangedPayload,
  onDestroyed?: () => void
): boolean {
  if (!owner || owner.isDestroyed()) {
    onDestroyed?.()

    return false
  }

  owner.send(PREVIEW_FILE_CHANGED_CHANNEL, payload)

  return true
}

/**
 * Tear `teardown` down the moment the owner window dies, not at the next
 * (never-arriving) change event: an fs.watch handle for a closed window
 * otherwise lingers until quit. Returns the unsubscribe for the watch's own
 * close().
 */
export function onPreviewWatchOwnerDestroyed(
  owner: PreviewWatchOwner | null | undefined,
  teardown: () => void
): () => void {
  if (!owner || typeof owner.once !== 'function') {
    return () => {}
  }

  owner.once('destroyed', teardown)

  return () => {
    owner.removeListener('destroyed', teardown)
  }
}
