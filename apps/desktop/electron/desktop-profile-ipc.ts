/**
 * Desktop profile preference, first-boot migration, and profile IPC controller.
 *
 * Extracted from `main.ts` so `desktopProfilePreferences`, route validation,
 * first-boot migration (`active-profile.json`), and `hermes:profile:*` IPC
 * registration live in one cohesive, Electron-independent module.
 */
import type { Dirent } from 'node:fs'
import fs from 'node:fs'
import path from 'node:path'

import {
  createDesktopProfilePreferences,
  type DesktopProfileRoute,
  registerDesktopProfilePreferenceIpc,
  validateRouteAgainstConnections
} from './desktop-profile'
import { migrateActiveProfileIfMissing as migrateActiveProfileIfMissingPure } from './profile-migration'

export interface DesktopProfileIpcTarget {
  handle: (channel: string, listener: (event: unknown, ...args: any[]) => unknown) => void
}

export interface DesktopProfileRuntimeDeps {
  configPath: string
  existsSync?: (target: string) => boolean
  hermesHome: string
  isHermesProcess: (pid: number) => boolean
  isValidProfileName: (name: string) => boolean
  now?: () => number
  onDefaultChanged?: (route: DesktopProfileRoute | null) => void
  readConnections: () => ReadonlyArray<{ id: string }>
  readFileSync?: (target: string, encoding: 'utf8') => string
  readdirSync?: (target: string, options?: { withFileTypes?: boolean }) => Dirent[]
  statSync?: (target: string) => { mtimeMs: number; size: number }
  writeFileAtomic: (target: string, content: string) => void
}

export interface DesktopProfileIpcDeps {
  assertCanMutateManagedPrimaryRouting: () => void
  reloadMainWindow: () => void
  teardownPrimaryBackendAndWait: () => Promise<unknown>
}

export interface DesktopProfileRuntime {
  migrateActiveProfileIfMissing: () => boolean
  preferences: ReturnType<typeof createDesktopProfilePreferences>
  readActive: () => null | string
  registerIpc: (ipc: DesktopProfileIpcTarget, ipcDeps: DesktopProfileIpcDeps) => void
  remember: (name: null | string) => null | string
  validateRoute: (route: DesktopProfileRoute) => void
}

/** Build the desktop profile preferences, migration, and IPC controller. */
export function createDesktopProfileRuntime(deps: DesktopProfileRuntimeDeps): DesktopProfileRuntime {
  const existsSync = deps.existsSync ?? (target => fs.existsSync(target))
  const readFileSync = deps.readFileSync ?? ((target, encoding) => fs.readFileSync(target, encoding))
  const statSync = deps.statSync ?? (target => fs.statSync(target))
  const readdirSync = deps.readdirSync ?? ((target, opts) => fs.readdirSync(target, opts as { withFileTypes: true }))
  const now = deps.now ?? (() => Date.now())

  const validateRoute = (route: DesktopProfileRoute) => {
    validateRouteAgainstConnections(route, deps.readConnections())
  }

  const preferences = createDesktopProfilePreferences(deps.configPath, {
    onDefaultChanged: deps.onDefaultChanged,
    validateRoute
  })

  let migrationAttempted = false

  const migrateActiveProfileIfMissing = (): boolean => {
    if (migrationAttempted) {
      return false
    }

    migrationAttempted = true

    return migrateActiveProfileIfMissingPure(deps.configPath, {
      existsSync,
      hermesHome: deps.hermesHome,
      isHermesProcess: deps.isHermesProcess,
      isValidProfileName: deps.isValidProfileName,
      legacyActivePath: path.join(deps.hermesHome, 'active_profile'),
      now,
      profilesRoot: path.join(deps.hermesHome, 'profiles'),
      readFileSync,
      readdirSync,
      statSync,
      writeJson: (target, decision) => {
        fs.mkdirSync(path.dirname(target), { recursive: true })
        deps.writeFileAtomic(target, JSON.stringify(decision, null, 2))
      }
    })
  }

  const registerIpc = (ipc: DesktopProfileIpcTarget, ipcDeps: DesktopProfileIpcDeps) => {
    registerDesktopProfilePreferenceIpc(ipc, preferences, connectionId =>
      deps.readConnections().some(connection => connection.id === connectionId)
    )

    ipc.handle('hermes:profile:get', async () => ({ profile: preferences.readActive() }))

    // Persistence-only sibling of hermes:profile:set: records the profile the
    // Desktop last used WITHOUT tearing down the backend or reloading the window.
    // An explicit default route wins at launch and is never replaced here.
    ipc.handle('hermes:profile:remember', async (_event, name) => ({
      profile: preferences.remember(name)
    }))

    ipc.handle('hermes:profile:set', async (_event, name) => {
      ipcDeps.assertCanMutateManagedPrimaryRouting()
      const next = preferences.remember(name)

      // Switching profiles is a backend re-home: relaunch the dashboard under the
      // new HERMES_HOME. Pool backends keep their own homes, so only the primary
      // is torn down.
      await ipcDeps.teardownPrimaryBackendAndWait()
      ipcDeps.reloadMainWindow()

      return { profile: next }
    })
  }

  return {
    migrateActiveProfileIfMissing,
    preferences,
    readActive: () => preferences.readActive(),
    registerIpc,
    remember: name => preferences.remember(name),
    validateRoute
  }
}
