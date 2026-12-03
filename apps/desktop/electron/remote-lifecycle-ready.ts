import { READY_IN_MERGED_OUTPUT_RE } from './backend-ready'
import { assertBootstrapNotSuperseded } from './ssh-connection'

export const READY_RE = READY_IN_MERGED_OUTPUT_RE // the remote log is `>> log 2>&1`: merged, not line-accurate
// On a busy remote host a healthy cold boot can take 60-150s before the
// freshly spawned `hermes serve --isolated` prints its READY line (event-loop
// stalls of 5-27s each during spawn storms are routine). The historical 45s
// budget gave up milliseconds before a healthy backend announced ready and
// surfaced a timeout toast (issue #94642). A roomier default absorbs the
// cold-start cost; a warm start still announces in well under a second.
export const DEFAULT_READY_TIMEOUT_MS = 120_000
// Never trust a deadline tighter than the warm-start path needs; floor at 45s
// (the historical default) so a malformed override can't reintroduce the loop.
export const MIN_READY_TIMEOUT_MS = 45_000
export const READY_POLL_INTERVAL_MS = 750

// shell-single-quote a value for safe interpolation into a remote command.
export function shq(value) {
  return `'${String(value).replace(/'/g, `'\\''`)}'`
}

export function validateRemotePath(p) {
  const s = String(p || '')

  if (!s) {
    throw new Error('Remote path must not be empty.')
  }

  // eslint-disable-next-line no-control-regex -- deliberately reject NUL in remote paths
  if (/[\x00\n\r]/.test(s)) {
    throw new Error('Unsafe remote path: contains NUL or newline.')
  }

  if (s === '~' || s.startsWith('~/') || s.startsWith('/')) {
    return
  }

  throw new Error(`Remote path must be absolute or start with ~/: "${s}"`)
}

export function expandRemotePath(p) {
  validateRemotePath(p)

  if (p === '~') {
    return '"$HOME"'
  }

  if (p.startsWith('~/')) {
    return '"$HOME"' + shq(p.slice(1))
  }

  return shq(p)
}

/**
 * Resolve the remote ready-port deadline. Honors the
 * HERMES_DESKTOP_REMOTE_READY_TIMEOUT_MS env override (for users on busy
 * hosts whose cold boots routinely exceed the default), clamped to a sane
 * floor so a bad value can't make boot flakier than the default.
 */
export function resolveReadyTimeoutMs(env = process.env) {
  const parsed = Number(env.HERMES_DESKTOP_REMOTE_READY_TIMEOUT_MS)

  if (Number.isFinite(parsed) && parsed > 0) {
    return Math.max(MIN_READY_TIMEOUT_MS, Math.round(parsed))
  }

  return DEFAULT_READY_TIMEOUT_MS
}

function remoteProfileMissingError(output) {
  const match = String(output || '').match(
    /Error: Profile ['"]([^'"]+)['"] does not exist\.?(?: Create it with: ([^\n]+))?/i
  )

  if (!match) {
    return null
  }

  const profile = match[1]
  const createCommand = match[2]?.trim()

  const err: any = new Error(
    `The remote Hermes profile '${profile}' does not exist. ` +
      `Select an existing remote profile${createCommand ? ` or create it with: ${createCommand}` : '.'}`
  )

  err.kind = 'remote-profile-missing'
  err.profile = profile

  return err
}

export async function scrapeReadyPort(
  ssh,
  logPath,
  { timeoutMs = resolveReadyTimeoutMs(), isAlive, signal }: any = {}
) {
  const deadline = Date.now() + timeoutMs
  const remoteLog = expandRemotePath(logPath)

  while (Date.now() < deadline) {
    assertBootstrapNotSuperseded(signal)

    let tail

    try {
      tail = await ssh.exec(`cat ${remoteLog} 2>/dev/null || true`)
    } catch {
      tail = ''
    }

    if (isAlive && !(await isAlive())) {
      const cause = remoteProfileMissingError(tail)

      if (cause) {
        throw cause
      }

      const err: any = new Error('Remote dashboard process exited before announcing its port.')
      err.kind = 'spawn-failed'
      throw err
    }

    const m = READY_RE.exec(String(tail || ''))

    if (m) {
      return parseInt(m[1], 10)
    }

    await new Promise(r => setTimeout(r, READY_POLL_INTERVAL_MS))
  }

  const err: any = new Error(`Timed out waiting for the remote dashboard to announce its port (${timeoutMs}ms).`)
  err.kind = 'ready-timeout'
  throw err
}
