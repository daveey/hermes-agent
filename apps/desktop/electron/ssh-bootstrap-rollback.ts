/**
 * Tear down an SSH bootstrap result whose publication lost the managed-update fence: exact-terminate the serve this
 * bootstrap owns (never a foreign one), drop its forward and transport, and surface a fence error so the managed
 * updater refuses to mutate a remote install with an unfenced serve.
 *
 * Electron-free; main.ts injects the terminators and its scope bookkeeping. Moved out of main.ts (its line cap).
 */

export type SshBootstrapRollbackDeps = {
  terminatePosix: (ssh, expected) => Promise<unknown>
  terminateWindows: (ssh, install: { hermesHome: string; hermesPath: string; python: string }, expected) => Promise<unknown>
  // Drop the scope's published state if it still points at this transport.
  releaseScope: () => void
}

export async function rollbackSshBootstrap(ssh, result, expectedProfile: string, boundaryError, deps: SshBootstrapRollbackDeps) {
  const cleanupErrors: string[] = []

  try {
    const expected = {
      ownershipId: result.ownershipId,
      pid: result.pid,
      spawnNonce: result.spawnNonce,
      profile: expectedProfile,
      hermesPath: result.hermesPath,
      hermesHome: result.hermesHome,
      startedAt: result.startedAt,
      creationTimeNs: result.creationTimeNs,
      creationTime: result.creationTime
    }

    if (result.platform?.os === 'Windows') {
      await deps.terminateWindows(
        ssh,
        { hermesPath: result.hermesPath, hermesHome: result.hermesHome, python: result.pythonPath },
        expected
      )
    } else if (result.platform?.os === 'Linux' || result.platform?.os === 'Darwin') {
      await deps.terminatePosix(ssh, expected)
    } else {
      cleanupErrors.push(`unsupported remote platform ${result.platform?.os || 'unknown'}`)
    }
  } catch (error: any) {
    cleanupErrors.push(String(error?.message || error))
  }

  try {
    await ssh.cancelForward(result.localPort, result.remotePort)
  } catch (error: any) {
    cleanupErrors.push(String(error?.message || error))
  }

  try {
    await ssh.close()
  } catch (error: any) {
    cleanupErrors.push(String(error?.message || error))
  }

  deps.releaseScope()

  if (cleanupErrors.length > 0) {
    const unsafe: any = new Error(
      `An SSH bootstrap crossed the managed-update gate and its exact owned serve could not be fenced: ${cleanupErrors.join('; ')}`
    )

    unsafe.code = 'managed-update-bootstrap-fence-failed'
    unsafe.unsafeManagedBootstrap = true
    unsafe.cause = boundaryError
    throw unsafe
  }
}
