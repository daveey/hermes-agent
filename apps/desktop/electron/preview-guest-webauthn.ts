/**
 * Guest-side WebAuthn bridge installed by `preview-guest-preload-entry.ts`
 * inside embedded `<webview>` tabs.
 *
 * Bridges `navigator.credentials.get({ publicKey })` and `.create({ publicKey })`
 * from the page's MAIN world to Electron's main process over a private
 * `MessageChannel` port (so untrusted page scripts cannot spoof IPC messages).
 *
 * Crucial behavior:
 * - Conditional mediation (`mediation: 'conditional'`, passive autofill probe
 *   on page load) is NOT intercepted, so visiting accounts.google.com never
 *   spontaneously pops up a QR code modal before the user chooses passkey sign-in.
 * - Non-publicKey credential calls (`password`, `federated`, etc.) pass through
 *   untouched to the browser's native `navigator.credentials`.
 */

export const PREVIEW_WEBAUTHN_START_CHANNEL = 'hermes:preview-webauthn:start'
export const PREVIEW_WEBAUTHN_CANCEL_CHANNEL = 'hermes:preview-webauthn:cancel'

/**
 * Generates the self-contained MAIN-world bootstrap script.
 * Receives a private `MessagePort` via a one-shot handshake token on `window`.
 */
export function buildMainWorldWebAuthnScript(initToken: string): string {
  return `(() => {
  if (window.__hermesWebAuthnInstalled) return;
  window.__hermesWebAuthnInstalled = true;
  const INIT_TOKEN = ${JSON.stringify(initToken)};
  let port = null;
  let seq = 0;
  const pending = new Map();

  function b64uToBuf(str) {
    const pad = str.length % 4 === 0 ? '' : '='.repeat(4 - (str.length % 4));
    const bin = atob(str.replace(/-/g, '+').replace(/_/g, '/') + pad);
    const arr = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
    return arr.buffer;
  }

  function bufToB64u(input) {
    if (!input) return '';
    const bytes = input instanceof ArrayBuffer
      ? new Uint8Array(input)
      : ArrayBuffer.isView(input)
        ? new Uint8Array(input.buffer, input.byteOffset, input.byteLength)
        : null;
    if (!bytes) return '';
    let bin = '';
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, '');
  }

  function mapError(msg) {
    const text = String(msg || 'Passkey sign-in failed');
    if (text.startsWith('SecurityError:')) {
      return new DOMException(text.slice('SecurityError:'.length).trim(), 'SecurityError');
    }
    if (text.startsWith('AbortError:')) {
      return new DOMException(text.slice('AbortError:'.length).trim(), 'AbortError');
    }
    const clean = text.startsWith('NotAllowedError:') ? text.slice('NotAllowedError:'.length).trim() : text;
    return new DOMException(clean, 'NotAllowedError');
  }

  function buildGetCredential(data) {
    const rawId = b64uToBuf(data.rawId);
    const clientDataJSON = b64uToBuf(data.response.clientDataJSON);
    const authenticatorData = b64uToBuf(data.response.authenticatorData);
    const signature = b64uToBuf(data.response.signature);
    const userHandle = data.response.userHandle ? b64uToBuf(data.response.userHandle) : null;
    const response = {
      clientDataJSON,
      authenticatorData,
      signature,
      userHandle
    };
    const cred = {
      id: data.id,
      rawId,
      type: 'public-key',
      authenticatorAttachment: data.authenticatorAttachment || 'cross-platform',
      response,
      getClientExtensionResults() { return {}; },
      toJSON() {
        return {
          id: data.id,
          rawId: data.rawId,
          type: 'public-key',
          authenticatorAttachment: data.authenticatorAttachment || 'cross-platform',
          clientExtensionResults: {},
          response: {
            clientDataJSON: data.response.clientDataJSON,
            authenticatorData: data.response.authenticatorData,
            signature: data.response.signature,
            ...(data.response.userHandle ? { userHandle: data.response.userHandle } : {})
          }
        };
      }
    };
    if (typeof PublicKeyCredential !== 'undefined' && PublicKeyCredential.prototype) {
      try { Object.setPrototypeOf(cred, PublicKeyCredential.prototype); } catch {}
    }
    return cred;
  }

  function buildCreateCredential(data) {
    const rawId = b64uToBuf(data.rawId);
    const clientDataJSON = b64uToBuf(data.response.clientDataJSON);
    const authenticatorData = data.response.authenticatorData ? b64uToBuf(data.response.authenticatorData) : new ArrayBuffer(0);
    const attestationObject = b64uToBuf(data.response.attestationObject);
    const transports = Array.isArray(data.response.transports) ? data.response.transports : ['hybrid'];
    const response = {
      clientDataJSON,
      attestationObject,
      getTransports() { return transports.slice(); },
      getAuthenticatorData() { return authenticatorData.slice(0); },
      getPublicKey() { return null; },
      getPublicKeyAlgorithm() { return -7; }
    };
    const cred = {
      id: data.id,
      rawId,
      type: 'public-key',
      authenticatorAttachment: data.authenticatorAttachment || 'cross-platform',
      response,
      getClientExtensionResults() { return {}; },
      toJSON() {
        return {
          id: data.id,
          rawId: data.rawId,
          type: 'public-key',
          authenticatorAttachment: data.authenticatorAttachment || 'cross-platform',
          clientExtensionResults: {},
          response: {
            clientDataJSON: data.response.clientDataJSON,
            attestationObject: data.response.attestationObject,
            transports: transports.slice()
          }
        };
      }
    };
    if (typeof PublicKeyCredential !== 'undefined' && PublicKeyCredential.prototype) {
      try { Object.setPrototypeOf(cred, PublicKeyCredential.prototype); } catch {}
    }
    return cred;
  }

  function onInitMessage(ev) {
    if (ev.source !== window || !ev.data || ev.data.__hermesWebAuthnInit !== INIT_TOKEN) return;
    if (!ev.ports || !ev.ports[0]) return;
    window.removeEventListener('message', onInitMessage);
    port = ev.ports[0];
    port.onmessage = (msgEv) => {
      const msg = msgEv.data;
      if (!msg || typeof msg.requestId !== 'string') return;
      const entry = pending.get(msg.requestId);
      if (!entry) return;
      pending.delete(msg.requestId);
      entry.cleanup();
      if (msg.ok) {
        entry.resolve(msg.result.kind === 'create' ? buildCreateCredential(msg.result) : buildGetCredential(msg.result));
      } else {
        entry.reject(mapError(msg.error));
      }
    };
    port.start();
  }
  window.addEventListener('message', onInitMessage);

  function dispatchHybrid(kind, payload, signal) {
    if (!port) {
      return Promise.reject(new DOMException('Passkey bridge is not ready', 'NotAllowedError'));
    }
    if (signal && signal.aborted) {
      return Promise.reject(new DOMException('The operation was aborted.', 'AbortError'));
    }
    const requestId = 'wa-' + (++seq) + '-' + Date.now();
    return new Promise((resolve, reject) => {
      const onAbort = () => {
        if (!pending.has(requestId)) return;
        pending.delete(requestId);
        try { port.postMessage({ type: 'cancel', requestId }); } catch {}
        reject(new DOMException('The operation was aborted.', 'AbortError'));
      };
      const cleanup = () => {
        if (signal) signal.removeEventListener('abort', onAbort);
      };
      if (signal) signal.addEventListener('abort', onAbort, { once: true });
      pending.set(requestId, { resolve, reject, cleanup });
      port.postMessage({ type: 'start', payload: { ...payload, requestId, kind } });
    });
  }

  const creds = navigator.credentials;
  if (!creds) return;
  const nativeGet = typeof creds.get === 'function' ? creds.get.bind(creds) : null;
  const nativeCreate = typeof creds.create === 'function' ? creds.create.bind(creds) : null;

  if (nativeGet) {
    Object.defineProperty(creds, 'get', {
      configurable: true,
      writable: true,
      value(options) {
        if (!options || typeof options !== 'object' || !options.publicKey) {
          return nativeGet(options);
        }
        // Never open a QR modal for silent conditional-mediation autofill probes.
        if (options.mediation === 'conditional') {
          return nativeGet(options);
        }
        const pk = options.publicKey;
        const allowCredentials = Array.isArray(pk.allowCredentials)
          ? pk.allowCredentials.map(d => ({
              id: bufToB64u(d.id),
              type: d.type || 'public-key',
              transports: Array.isArray(d.transports) ? d.transports : undefined
            }))
          : undefined;
        return dispatchHybrid(
          'get',
          {
            rpId: pk.rpId || location.hostname,
            challenge: bufToB64u(pk.challenge),
            allowCredentials,
            userVerification: pk.userVerification,
            timeoutMs: typeof pk.timeout === 'number' ? pk.timeout : undefined
          },
          options.signal
        );
      }
    });
  }

  if (nativeCreate) {
    Object.defineProperty(creds, 'create', {
      configurable: true,
      writable: true,
      value(options) {
        if (!options || typeof options !== 'object' || !options.publicKey) {
          return nativeCreate(options);
        }
        const pk = options.publicKey;
        const excludeCredentials = Array.isArray(pk.excludeCredentials)
          ? pk.excludeCredentials.map(d => ({
              id: bufToB64u(d.id),
              type: d.type || 'public-key',
              transports: Array.isArray(d.transports) ? d.transports : undefined
            }))
          : undefined;
        return dispatchHybrid(
          'create',
          {
            rp: pk.rp ? { id: pk.rp.id || location.hostname, name: pk.rp.name } : { id: location.hostname },
            user: pk.user
              ? { id: bufToB64u(pk.user.id), name: pk.user.name, displayName: pk.user.displayName }
              : { id: '' },
            challenge: bufToB64u(pk.challenge),
            pubKeyCredParams: Array.isArray(pk.pubKeyCredParams) ? pk.pubKeyCredParams : [{ type: 'public-key', alg: -7 }],
            excludeCredentials,
            authenticatorSelection: pk.authenticatorSelection,
            timeoutMs: typeof pk.timeout === 'number' ? pk.timeout : undefined
          },
          options.signal
        );
      }
    });
  }
})();`
}

export interface GuestWebAuthnDeps {
  executeInMainWorld: (code: string) => Promise<unknown>
  invoke: (channel: string, ...args: unknown[]) => Promise<unknown>
  postInitMessage: (token: string, port: MessagePort) => void
  randomToken: () => string
}

export function installGuestWebAuthnBridge(deps: GuestWebAuthnDeps): void {
  const token = deps.randomToken()
  const channel = new MessageChannel()
  const preloadPort = channel.port1
  const mainWorldPort = channel.port2

  preloadPort.onmessage = ev => {
    const msg = ev.data as { type?: string; requestId?: string; payload?: Record<string, unknown> } | null

    if (!msg || typeof msg !== 'object') {return}

    if (msg.type === 'cancel' && typeof msg.requestId === 'string') {
      void deps.invoke(PREVIEW_WEBAUTHN_CANCEL_CHANNEL, msg.requestId).catch(() => undefined)

      return
    }

    if (msg.type === 'start' && msg.payload && typeof msg.payload.requestId === 'string') {
      const requestId = msg.payload.requestId
      deps
        .invoke(PREVIEW_WEBAUTHN_START_CHANNEL, msg.payload)
        .then(result => {
          preloadPort.postMessage({ requestId, ok: true, result })
        })
        .catch((err: unknown) => {
          const message = err instanceof Error ? err.message : String(err)
          preloadPort.postMessage({ requestId, ok: false, error: message })
        })
    }
  }

  preloadPort.start()

  void deps
    .executeInMainWorld(buildMainWorldWebAuthnScript(token))
    .then(() => {
      deps.postInitMessage(token, mainWorldPort)
    })
    .catch(() => {
      preloadPort.close()
      mainWorldPort.close()
    })
}
