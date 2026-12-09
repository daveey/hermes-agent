/**
 * Main-process IPC coordinator for FIDO2 Hybrid (caBLE v2) passkey ceremonies
 * initiated by embedded `<webview>` preview guests.
 *
 * Security invariants:
 * - Only `<webview>` guests riding an admitted preview-family session
 *   (`isPreviewGuestSession(sender.session)`) may invoke `start`.
 * - The relying-party `origin` is ALWAYS derived from `event.senderFrame.url`,
 *   never from any renderer-supplied field.
 * - Active ceremonies are automatically aborted if the guest navigates away or
 *   is destroyed, so a stale QR code modal can never linger.
 */
import type { IpcMain, IpcMainInvokeEvent, WebContents } from 'electron'

import { isPreviewGuestSession } from './preview-guest-throttle'
import {
  type BleScannerFactory,
  createMacBleScannerFactory,
  type HybridCeremonyStage,
  type HybridCreateRequest,
  type HybridDescriptor,
  type HybridGetRequest,
  type HybridWebAuthnRequest,
  type HybridWebAuthnResponse,
  runHybridWebAuthnCeremony,
  validateRpId
} from './preview-webauthn-cable'

export const PREVIEW_WEBAUTHN_START_CHANNEL = 'hermes:preview-webauthn:start'
export const PREVIEW_WEBAUTHN_CANCEL_CHANNEL = 'hermes:preview-webauthn:cancel'
export const PREVIEW_WEBAUTHN_STATE_CHANNEL = 'hermes:preview-webauthn:state'

export interface PreviewWebAuthnStateEvent {
  requestId: string
  webContentsId: number
  closed?: boolean
  kind?: 'get' | 'create'
  rpId?: string
  origin?: string
  qrUrl?: string
  stage?: HybridCeremonyStage
}

export interface PreviewWebAuthnStartPayload {
  requestId: string
  kind: 'get' | 'create'
  rpId?: string
  rp?: { id?: string; name?: string }
  user?: { id: string; name?: string; displayName?: string }
  challenge: string
  allowCredentials?: HybridDescriptor[]
  excludeCredentials?: HybridDescriptor[]
  pubKeyCredParams?: Array<{ type: 'public-key'; alg: number }>
  userVerification?: 'required' | 'preferred' | 'discouraged'
  authenticatorSelection?: {
    residentKey?: 'required' | 'preferred' | 'discouraged'
    requireResidentKey?: boolean
    userVerification?: 'required' | 'preferred' | 'discouraged'
  }
  timeoutMs?: number
}

interface ActiveCeremony {
  ceremonyId: string
  guestRequestKey: string
  guest: WebContents
  host: WebContents | null
  controller: AbortController
  closed: boolean
  cleanupListeners: () => void
}

export interface RegisterPreviewWebAuthnDeps {
  appPath: string
  createBleScanner?: BleScannerFactory
  runCeremony?: typeof runHybridWebAuthnCeremony
  isAllowedGuest?: (sender: WebContents) => boolean
}

function defaultIsAllowedGuest(sender: WebContents): boolean {
  return sender.getType() === 'webview' && isPreviewGuestSession(sender.session)
}

function sendState(host: WebContents | null, payload: PreviewWebAuthnStateEvent): void {
  if (!host || host.isDestroyed()) {return}

  try {
    host.send(PREVIEW_WEBAUTHN_STATE_CHANNEL, payload)
  } catch {
    // Host window torn down mid-ceremony
  }
}

export function registerPreviewWebAuthnIpc(
  ipcMain: Pick<IpcMain, 'handle'>,
  deps: RegisterPreviewWebAuthnDeps
): { activeCount: () => number; cancelAll: () => void } {
  const byCeremonyId = new Map<string, ActiveCeremony>()
  const byGuestRequestKey = new Map<string, ActiveCeremony>()
  const byGuestId = new Map<number, ActiveCeremony>()
  let ceremonySeq = 0
  const scannerFactory = deps.createBleScanner ?? createMacBleScannerFactory(deps.appPath)
  const runCeremony = deps.runCeremony ?? runHybridWebAuthnCeremony
  const isAllowedGuest = deps.isAllowedGuest ?? defaultIsAllowedGuest

  const finalizeCeremony = (ceremony: ActiveCeremony, abort: boolean) => {
    if (byCeremonyId.get(ceremony.ceremonyId) === ceremony) {
      byCeremonyId.delete(ceremony.ceremonyId)
    }

    if (byGuestRequestKey.get(ceremony.guestRequestKey) === ceremony) {
      byGuestRequestKey.delete(ceremony.guestRequestKey)
    }

    if (byGuestId.get(ceremony.guest.id) === ceremony) {
      byGuestId.delete(ceremony.guest.id)
    }

    ceremony.cleanupListeners()

    if (abort && !ceremony.controller.signal.aborted) {
      ceremony.controller.abort()
    }

    if (!ceremony.closed) {
      ceremony.closed = true
      sendState(ceremony.host, {
        requestId: ceremony.ceremonyId,
        webContentsId: ceremony.guest.id,
        closed: true
      })
    }
  }

  const abortCeremony = (ceremony: ActiveCeremony) => finalizeCeremony(ceremony, true)

  ipcMain.handle(
    PREVIEW_WEBAUTHN_START_CHANNEL,
    async (event: IpcMainInvokeEvent, raw: PreviewWebAuthnStartPayload): Promise<HybridWebAuthnResponse> => {
      const sender = event.sender

      if (!isAllowedGuest(sender)) {
        throw new Error('SecurityError: Passkey bridge is only available to embedded browser tabs')
      }

      const frameUrl = event.senderFrame?.url || sender.getURL()
      let origin: string

      try {
        origin = new URL(frameUrl).origin
      } catch {
        throw new Error('SecurityError: Cannot determine origin for passkey request')
      }

      if (!raw || typeof raw.requestId !== 'string' || !raw.requestId || typeof raw.challenge !== 'string') {
        throw new Error('NotAllowedError: Invalid WebAuthn request payload')
      }

      const kind = raw.kind === 'create' ? 'create' : 'get'
      const requestedRpId = kind === 'create' ? raw.rp?.id : raw.rpId
      const validatedRpId = validateRpId(origin, requestedRpId)

      let request: HybridWebAuthnRequest

      if (kind === 'create') {
        if (!raw.user || typeof raw.user.id !== 'string' || !Array.isArray(raw.pubKeyCredParams)) {
          throw new Error('NotAllowedError: Incomplete passkey creation options')
        }

        const createReq: HybridCreateRequest = {
          kind: 'create',
          origin,
          rp: { id: validatedRpId, name: raw.rp?.name },
          user: raw.user,
          challenge: raw.challenge,
          pubKeyCredParams: raw.pubKeyCredParams,
          excludeCredentials: raw.excludeCredentials,
          authenticatorSelection: raw.authenticatorSelection,
          timeoutMs: raw.timeoutMs
        }

        request = createReq
      } else {
        const getReq: HybridGetRequest = {
          kind: 'get',
          origin,
          rpId: validatedRpId,
          challenge: raw.challenge,
          allowCredentials: raw.allowCredentials,
          userVerification: raw.userVerification,
          timeoutMs: raw.timeoutMs
        }

        request = getReq
      }

      // Cancel any previous in-flight ceremony for this guest tab.
      const existing = byGuestId.get(sender.id)

      if (existing) {
        abortCeremony(existing)
      }

      const host = sender.hostWebContents ?? null
      const controller = new AbortController()
      const ceremonyId = `wa-ceremony-${++ceremonySeq}`
      const guestRequestKey = `${sender.id}:${raw.requestId}`

      const onGuestDestroyed = () => abortCeremony(ceremony)

      const onGuestNavigate = (_e: unknown, _url: string, isInPlace: boolean, isMainFrame: boolean) => {
        if (isMainFrame && !isInPlace) {
          abortCeremony(ceremony)
        }
      }

      sender.once('destroyed', onGuestDestroyed)
      sender.on('did-start-navigation', onGuestNavigate)

      const ceremony: ActiveCeremony = {
        ceremonyId,
        guestRequestKey,
        guest: sender,
        host,
        controller,
        closed: false,
        cleanupListeners: () => {
          if (!sender.isDestroyed()) {
            sender.removeListener('destroyed', onGuestDestroyed)
            sender.removeListener('did-start-navigation', onGuestNavigate)
          }
        }
      }

      byCeremonyId.set(ceremonyId, ceremony)
      byGuestRequestKey.set(guestRequestKey, ceremony)
      byGuestId.set(sender.id, ceremony)

      let latestQrUrl = ''

      try {
        return await runCeremony(
          request,
          {
            onQrReady: qrUrl => {
              if (ceremony.closed) {
                return
              }

              latestQrUrl = qrUrl
              sendState(host, {
                requestId: ceremonyId,
                webContentsId: sender.id,
                kind,
                rpId: validatedRpId,
                origin,
                qrUrl,
                stage: 'qr'
              })
            },
            onStageChange: stage => {
              if (ceremony.closed) {
                return
              }

              sendState(host, {
                requestId: ceremonyId,
                webContentsId: sender.id,
                kind,
                rpId: validatedRpId,
                origin,
                qrUrl: latestQrUrl,
                stage
              })
            }
          },
          controller.signal,
          { createBleScanner: scannerFactory }
        )
      } finally {
        finalizeCeremony(ceremony, false)
      }
    }
  )

  ipcMain.handle(PREVIEW_WEBAUTHN_CANCEL_CHANNEL, (event: IpcMainInvokeEvent, requestId: unknown) => {
    if (typeof requestId !== 'string' || !requestId) {
      return false
    }

    const senderId = event.sender.id
    const ceremony = byCeremonyId.get(requestId) ?? byGuestRequestKey.get(`${senderId}:${requestId}`)

    if (!ceremony) {
      return false
    }

    // Only the originating guest OR its owning host window may cancel.
    if (senderId !== ceremony.guest.id && senderId !== ceremony.host?.id) {
      return false
    }

    abortCeremony(ceremony)

    return true
  })

  return {
    activeCount: () => byCeremonyId.size,
    cancelAll: () => {
      for (const ceremony of [...byCeremonyId.values()]) {
        abortCeremony(ceremony)
      }
    }
  }
}
