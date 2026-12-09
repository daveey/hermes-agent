import QRCode from 'qrcode'
import type { RefObject } from 'react'
import { useCallback, useEffect, useState } from 'react'

export type PreviewPasskeyStage =
  | 'qr'
  | 'bluetooth_off'
  | 'bluetooth_unauthorized'
  | 'bluetooth_unsupported'
  | 'connecting'
  | 'confirming'

export interface PreviewPasskeyState {
  requestId: string
  kind: 'get' | 'create'
  rpId: string
  origin: string
  qrUrl: string
  stage: PreviewPasskeyStage
}

function stageMessage(stage: PreviewPasskeyStage): { label: string; isError?: boolean } {
  switch (stage) {
    case 'connecting':
      return { label: 'Connecting to your device…' }

    case 'confirming':
      return { label: 'Confirm the passkey on your phone or tablet…' }

    case 'bluetooth_off':
      return { label: 'Turn on Bluetooth on your Mac to connect to your phone.', isError: true }

    case 'bluetooth_unauthorized':
      return {
        label: 'Allow Bluetooth for Hermes in System Settings → Privacy & Security → Bluetooth.',
        isError: true
      }

    case 'bluetooth_unsupported':
      return { label: 'Bluetooth is unavailable on this device.', isError: true }

    case 'qr':

    default:
      return { label: 'Scan this QR code with your phone or tablet camera' }
  }
}

export function PreviewPasskeyModal({
  state,
  onCancel
}: {
  state: PreviewPasskeyState
  onCancel: () => void
}) {
  const [qrDataUrl, setQrDataUrl] = useState<string>('')

  useEffect(() => {
    let active = true

    if (!state.qrUrl) {
      setQrDataUrl('')

      return
    }

    void QRCode.toDataURL(state.qrUrl, {
      errorCorrectionLevel: 'M',
      margin: 2,
      width: 220,
      color: { dark: '#111111', light: '#ffffff' }
    })
      .then(url => {
        if (active) {setQrDataUrl(url)}
      })
      .catch(() => {
        if (active) {setQrDataUrl('')}
      })

    return () => {
      active = false
    }
  }, [state.qrUrl])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        onCancel()
      }
    }

    window.addEventListener('keydown', onKeyDown)

    return () => window.removeEventListener('keydown', onKeyDown)
  }, [onCancel])

  const { label, isError } = stageMessage(state.stage)
  const heading = state.kind === 'create' ? 'Create a passkey' : 'Sign in with a passkey'

  return (
    <div
      aria-label={heading}
      aria-modal="true"
      className="absolute inset-0 z-50 flex items-center justify-center bg-black/55 p-4 backdrop-blur-[2px]"
      data-slot="preview-passkey-modal"
      role="dialog"
    >
      <div className="flex w-full max-w-[320px] flex-col items-center gap-3.5 rounded-xl border border-border bg-card p-5 text-center text-card-foreground shadow-xl">
        <div className="flex flex-col gap-1">
          <h3 className="text-sm font-semibold tracking-tight">{heading}</h3>
          <p className="font-mono text-xs text-muted-foreground">{state.rpId}</p>
        </div>

        <div className="flex h-[220px] w-[220px] items-center justify-center rounded-lg bg-white p-2 shadow-inner">
          {qrDataUrl ? (
            <img
              alt={`Passkey QR code for ${state.rpId}`}
              className="h-full w-full select-none object-contain"
              draggable={false}
              src={qrDataUrl}
            />
          ) : (
            <span className="text-xs text-neutral-500">Generating QR code…</span>
          )}
        </div>

        <p
          className={`text-xs leading-relaxed ${isError ? 'text-destructive' : 'text-muted-foreground'}`}
          data-slot="preview-passkey-status"
        >
          {label}
        </p>

        <button
          className="mt-0.5 inline-flex h-8 items-center justify-center rounded-md border border-border bg-secondary px-4 text-xs font-medium text-secondary-foreground transition-colors hover:bg-secondary/80"
          data-slot="preview-passkey-cancel"
          onClick={onCancel}
          type="button"
        >
          Cancel
        </button>
      </div>
    </div>
  )
}

export function PreviewPasskeyOverlay({
  webviewRef
}: {
  webviewRef: RefObject<{ getWebContentsId?: () => number } | null>
}) {
  const [passkeyState, setPasskeyState] = useState<PreviewPasskeyState | null>(null)

  useEffect(() => {
    const subscribe = window.hermesDesktop?.onPreviewWebAuthnState

    if (!subscribe) {
      return
    }

    return subscribe(payload => {
      let ownId: number | null = null

      try {
        ownId = webviewRef.current?.getWebContentsId?.() ?? null
      } catch {
        ownId = null
      }

      if (ownId === null || payload.webContentsId !== ownId) {
        return
      }

      if (payload.closed) {
        setPasskeyState(prev => (prev && prev.requestId === payload.requestId ? null : prev))

        return
      }

      setPasskeyState({
        kind: payload.kind ?? 'get',
        origin: payload.origin ?? '',
        qrUrl: payload.qrUrl ?? '',
        requestId: payload.requestId,
        rpId: payload.rpId ?? '',
        stage: payload.stage ?? 'qr'
      })
    })
  }, [webviewRef])

  const cancelPasskey = useCallback(() => {
    setPasskeyState(prev => {
      if (prev) {
        void window.hermesDesktop?.cancelPreviewWebAuthn?.(prev.requestId)
      }

      return null
    })
  }, [])

  return passkeyState ? <PreviewPasskeyModal onCancel={cancelPasskey} state={passkeyState} /> : null
}
