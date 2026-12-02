/**
 * Desktop ↔ Hub version & API protocol handshake.
 *
 * Compares the connected backend's ``GET /api/health`` metadata against this
 * Desktop build's expected ``api_protocol_version`` (and git branch when both
 * sides report a concrete branch name) so a branch/protocol mismatch surfaces
 * immediately instead of silently failing with 405s or stale status dots.
 */

export const EXPECTED_API_PROTOCOL_VERSION = 2

export interface BackendHealthHandshake {
  ok?: boolean
  version?: string
  displayVersion?: string
  commit?: string | null
  git_branch?: string | null
  git_sha?: string | null
  api_protocol_version?: number | null
}

export interface VersionMismatchInfo {
  key: string
  reason: 'protocol' | 'branch' | 'protocol_and_branch'
  localLabel: string
  remoteLabel: string
  expectedProtocol: number
  remoteProtocol: number | null
  localBranch: string | null
  remoteBranch: string | null
}

function normalizeBranch(branch: string | null | undefined): string | null {
  if (typeof branch !== 'string') {
    return null
  }

  const trimmed = branch.trim()

  if (!trimmed || trimmed === 'HEAD') {
    return null
  }

  return trimmed
}

export function getLocalBuildBranch(): string | null {
  if (typeof __HERMES_BUILD_GIT_BRANCH__ === 'string') {
    return normalizeBranch(__HERMES_BUILD_GIT_BRANCH__)
  }

  return null
}

function formatEndpointLabel(
  branch: string | null,
  protocol: number | null,
  sha?: string | null
): string {
  const protoTag = protocol === null ? 'legacy' : `v${protocol}`

  if (branch) {
    return `${branch} (${protoTag})`
  }

  const shortSha = typeof sha === 'string' && sha.trim() ? sha.trim().slice(0, 8) : null

  return shortSha ? `${protoTag}@${shortSha}` : protoTag
}

export function evaluateVersionHandshake(
  health: BackendHealthHandshake | null | undefined,
  options?: {
    expectedProtocol?: number
    localBranch?: string | null
  }
): VersionMismatchInfo | null {
  if (!health || typeof health !== 'object' || health.ok !== true) {
    return null
  }

  const expectedProtocol = options?.expectedProtocol ?? EXPECTED_API_PROTOCOL_VERSION

  const localBranch = normalizeBranch(
    options && 'localBranch' in options ? options.localBranch : getLocalBuildBranch()
  )

  const remoteBranch = normalizeBranch(health.git_branch)

  const remoteProtocol =
    typeof health.api_protocol_version === 'number' && Number.isFinite(health.api_protocol_version)
      ? health.api_protocol_version
      : null

  const protocolMismatch = remoteProtocol !== expectedProtocol
  const branchMismatch = Boolean(localBranch && remoteBranch && localBranch !== remoteBranch)

  if (!protocolMismatch && !branchMismatch) {
    return null
  }

  const reason: VersionMismatchInfo['reason'] =
    protocolMismatch && branchMismatch
      ? 'protocol_and_branch'
      : protocolMismatch
        ? 'protocol'
        : 'branch'

  const localLabel = formatEndpointLabel(localBranch, expectedProtocol)
  const remoteLabel = formatEndpointLabel(remoteBranch, remoteProtocol, health.git_sha ?? health.commit)

  return {
    key: `${localLabel}::${remoteLabel}`,
    reason,
    localLabel,
    remoteLabel,
    expectedProtocol,
    remoteProtocol,
    localBranch,
    remoteBranch
  }
}

export function formatVersionMismatchMessage(mismatch: VersionMismatchInfo): string {
  return `Desktop (${mismatch.localLabel}) and Hub (${mismatch.remoteLabel}) version mismatch — rebuild/sync before trusting status`
}
