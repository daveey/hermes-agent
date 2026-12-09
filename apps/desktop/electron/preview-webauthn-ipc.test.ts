import { EventEmitter } from 'node:events'

import type { IpcMainInvokeEvent, WebContents } from 'electron'
import { describe, expect, it } from 'vitest'

import {
  PREVIEW_WEBAUTHN_CANCEL_CHANNEL,
  PREVIEW_WEBAUTHN_START_CHANNEL,
  PREVIEW_WEBAUTHN_STATE_CHANNEL,
  type PreviewWebAuthnStateEvent,
  registerPreviewWebAuthnIpc
} from './preview-webauthn-ipc'

function makeFakeContents(id: number, url: string, host?: WebContents) {
  const ee = new EventEmitter()
  const sent: Array<{ channel: string; payload: unknown }> = []

  const wc = Object.assign(ee, {
    id,
    hostWebContents: host,
    getType: () => (host ? 'webview' : 'window'),
    getURL: () => url,
    isDestroyed: () => false,
    send: (channel: string, payload: unknown) => {
      sent.push({ channel, payload })
    }
  })

  return { wc: wc as unknown as WebContents, sent }
}

describe('registerPreviewWebAuthnIpc', () => {
  it('rejects non-preview senders', async () => {
    const handlers = new Map<string, (...args: any[]) => any>()
    registerPreviewWebAuthnIpc(
      { handle: (ch, fn) => handlers.set(ch, fn) },
      { appPath: '/tmp', isAllowedGuest: () => false }
    )
    const { wc } = makeFakeContents(10, 'https://accounts.google.com')
    const start = handlers.get(PREVIEW_WEBAUTHN_START_CHANNEL)!
    await expect(
      start({ sender: wc, senderFrame: { url: 'https://accounts.google.com' } } as unknown as IpcMainInvokeEvent, {
        requestId: 'r1',
        kind: 'get',
        rpId: 'google.com',
        challenge: 'YWJj'
      })
    ).rejects.toThrow(/SecurityError/)
  })

  it('derives origin from senderFrame.url, forwards QR state to host, and cancels cleanly', async () => {
    const handlers = new Map<string, (...args: any[]) => any>()
    let capturedOrigin = ''
    let capturedSignal: AbortSignal | null = null

    const ctrl = registerPreviewWebAuthnIpc(
      { handle: (ch, fn) => handlers.set(ch, fn) },
      {
        appPath: '/tmp',
        isAllowedGuest: () => true,
        runCeremony: async (req, callbacks, signal) => {
          capturedOrigin = req.origin
          capturedSignal = signal
          callbacks.onQrReady('FIDO:/123456')
          callbacks.onStageChange('qr')

          return new Promise((_resolve, reject) => {
            signal.addEventListener('abort', () => reject(new Error('NotAllowedError: cancelled')))
          })
        }
      }
    )

    const { wc: host, sent } = makeFakeContents(1, 'http://localhost:5174/')
    const { wc: guest } = makeFakeContents(2, 'https://accounts.google.com/v3/signin', host)

    const start = handlers.get(PREVIEW_WEBAUTHN_START_CHANNEL)!
    const cancel = handlers.get(PREVIEW_WEBAUTHN_CANCEL_CHANNEL)!

    const pending = start(
      { sender: guest, senderFrame: { url: 'https://accounts.google.com/v3/signin' } } as unknown as IpcMainInvokeEvent,
      {
        requestId: 'req-1',
        kind: 'get',
        rpId: 'google.com',
        challenge: 'YWJj'
      }
    )

    expect(capturedOrigin).toBe('https://accounts.google.com')
    expect(ctrl.activeCount()).toBe(1)

    const qrEvent = sent.find(
      s => s.channel === PREVIEW_WEBAUTHN_STATE_CHANNEL && (s.payload as PreviewWebAuthnStateEvent).qrUrl === 'FIDO:/123456'
    )?.payload as PreviewWebAuthnStateEvent | undefined

    expect(qrEvent).toBeDefined()
    const ceremonyId = qrEvent!.requestId

    // In-place SPA navigation (pushState/hash) must NOT abort the ceremony
    guest.emit('did-start-navigation', {}, 'https://accounts.google.com/v3/signin#passkey', true, true)
    expect(capturedSignal!.aborted).toBe(false)
    expect(ctrl.activeCount()).toBe(1)

    // Foreign sender cannot cancel
    expect(cancel({ sender: { id: 999 } } as unknown as IpcMainInvokeEvent, ceremonyId)).toBe(false)
    expect(ctrl.activeCount()).toBe(1)

    // Host window can cancel using main-minted ceremonyId
    expect(cancel({ sender: host } as unknown as IpcMainInvokeEvent, ceremonyId)).toBe(true)
    expect(capturedSignal!.aborted).toBe(true)
    await expect(pending).rejects.toThrow(/NotAllowedError/)
    expect(ctrl.activeCount()).toBe(0)
    const last = sent.at(-1)!.payload as PreviewWebAuthnStateEvent
    expect(last.closed).toBe(true)
  })

  it('isolates concurrent tabs that supply the same raw requestId', async () => {
    const handlers = new Map<string, (...args: any[]) => any>()
    const signals = new Map<string, AbortSignal>()

    const ctrl = registerPreviewWebAuthnIpc(
      { handle: (ch, fn) => handlers.set(ch, fn) },
      {
        appPath: '/tmp',
        isAllowedGuest: () => true,
        runCeremony: async (req, callbacks, signal) => {
          signals.set(req.origin, signal)
          callbacks.onQrReady(`FIDO:/${req.origin}`)

          return new Promise((_resolve, reject) => {
            signal.addEventListener('abort', () => reject(new Error('NotAllowedError: cancelled')))
          })
        }
      }
    )

    const { wc: host } = makeFakeContents(1, 'http://localhost:5174/')
    const { wc: guestA } = makeFakeContents(2, 'https://a.example.com/', host)
    const { wc: guestB } = makeFakeContents(3, 'https://b.example.com/', host)

    const start = handlers.get(PREVIEW_WEBAUTHN_START_CHANNEL)!
    const cancel = handlers.get(PREVIEW_WEBAUTHN_CANCEL_CHANNEL)!

    const pendingA = start(
      { sender: guestA, senderFrame: { url: 'https://a.example.com/' } } as unknown as IpcMainInvokeEvent,
      { requestId: 'same-id', kind: 'get', rpId: 'a.example.com', challenge: 'YWJj' }
    )

    const pendingB = start(
      { sender: guestB, senderFrame: { url: 'https://b.example.com/' } } as unknown as IpcMainInvokeEvent,
      { requestId: 'same-id', kind: 'get', rpId: 'b.example.com', challenge: 'YWJj' }
    )

    expect(ctrl.activeCount()).toBe(2)

    // Guest A cancelling its raw requestId must only abort A, leaving B active
    expect(cancel({ sender: guestA } as unknown as IpcMainInvokeEvent, 'same-id')).toBe(true)
    await expect(pendingA).rejects.toThrow(/NotAllowedError/)
    expect(signals.get('https://a.example.com')!.aborted).toBe(true)
    expect(signals.get('https://b.example.com')!.aborted).toBe(false)
    expect(ctrl.activeCount()).toBe(1)

    // Cleanup B
    expect(cancel({ sender: guestB } as unknown as IpcMainInvokeEvent, 'same-id')).toBe(true)
    await expect(pendingB).rejects.toThrow(/NotAllowedError/)
    expect(ctrl.activeCount()).toBe(0)
  })
})
