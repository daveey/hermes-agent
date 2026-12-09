/**
 * FIDO2 Hybrid Transport (caBLE v2 / CTAP 2.2) client for Hermes Desktop's
 * embedded `<webview>` browser.
 *
 * Electron's `//content` layer does not ship Chrome's `//chrome/browser/webauthn`
 * QR code dialog UI, so `navigator.credentials.get/create` hangs silently when
 * a user tries to sign in with a phone passkey (e.g. Google Accounts).
 *
 * This module implements the standard CTAP 2.2 caBLE v2 protocol directly using
 * Node's built-in `node:crypto`, `ws`, and the macOS CoreBluetooth BLE scanner
 * helper (`dist/native/cable-ble-scanner`):
 *   1. Generates an ephemeral P-256 identity keypair + 16-byte QR secret and
 *      encodes the `FIDO:/<digits>` QR payload.
 *   2. Listens for matching 20-byte BLE service-data adverts on UUID 0xFFF9.
 *   3. Decrypts & authenticates the EID (AES-256-ECB + 4-byte HMAC-SHA256) to
 *      recover the 10-byte nonce, 3-byte routing ID, and tunnel server domain.
 *   4. Connects to `wss://<domain>/cable/connect/<routingId>/<tunnelId>`
 *      (subprotocol `fido.cable`), completes the `Noise_KNpsk0_P256_AESGCM_SHA256`
 *      handshake, processes the post-handshake message, and exchanges CTAP2
 *      `authenticatorGetAssertion` (0x02) or `authenticatorMakeCredential` (0x01).
 */
import { type ChildProcess, spawn } from 'node:child_process'
import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'

import WebSocket from 'ws'

import { type CborKey, type CborValue, decodeCbor, encodeCbor } from './preview-webauthn-cbor'

export const CABLE_QR_PREFIX = 'FIDO:/'
export const CABLE_WS_SUBPROTOCOL = 'fido.cable'

const ASSIGNED_TUNNEL_DOMAINS = ['cable.ua5v.com', 'cable.auth.com'] as const
const BASE32_CHARS = 'abcdefghijklmnopqrstuvwxyz234567'
const HASHED_DOMAIN_TLDS = ['com', 'org', 'net', 'info'] as const

const NOISE_KNPSK0_PROTOCOL_NAME = 'Noise_KNpsk0_P256_AESGCM_SHA256'
const CRYPTER_PADDING_GRANULARITY = 32
const MAX_SEQUENCE = (1 << 24) - 1

export const enum DerivedValueType {
  EIDKey = 1,
  TunnelID = 2,
  PSK = 3
}

const enum CableMessageType {
  Shutdown = 0,
  CTAP = 1,
  Update = 2
}

const CTAP_CMD_MAKE_CREDENTIAL = 0x01
const CTAP_CMD_GET_ASSERTION = 0x02
const CTAP_STATUS_OK = 0x00

export type HybridRequestKind = 'get' | 'create'

export interface HybridDescriptor {
  id: string // base64url
  type: 'public-key'
  transports?: string[]
}

export interface HybridGetRequest {
  kind: 'get'
  origin: string
  rpId: string
  challenge: string // base64url
  allowCredentials?: HybridDescriptor[]
  userVerification?: 'required' | 'preferred' | 'discouraged'
  timeoutMs?: number
}

export interface HybridCreateRequest {
  kind: 'create'
  origin: string
  rp: { id: string; name?: string }
  user: { id: string; name?: string; displayName?: string } // id is base64url
  challenge: string // base64url
  pubKeyCredParams: Array<{ type: 'public-key'; alg: number }>
  excludeCredentials?: HybridDescriptor[]
  authenticatorSelection?: {
    residentKey?: 'required' | 'preferred' | 'discouraged'
    requireResidentKey?: boolean
    userVerification?: 'required' | 'preferred' | 'discouraged'
  }
  timeoutMs?: number
}

export type HybridWebAuthnRequest = HybridGetRequest | HybridCreateRequest

export interface HybridGetResponse {
  kind: 'get'
  id: string // base64url
  rawId: string // base64url
  type: 'public-key'
  authenticatorAttachment: 'cross-platform'
  response: {
    clientDataJSON: string // base64url
    authenticatorData: string // base64url
    signature: string // base64url
    userHandle: string | null // base64url or null
  }
}

export interface HybridCreateResponse {
  kind: 'create'
  id: string // base64url
  rawId: string // base64url
  type: 'public-key'
  authenticatorAttachment: 'cross-platform'
  response: {
    clientDataJSON: string // base64url
    authenticatorData: string // base64url
    attestationObject: string // base64url
    transports: string[]
  }
}

export type HybridWebAuthnResponse = HybridGetResponse | HybridCreateResponse

export type HybridCeremonyStage =
  | 'qr'
  | 'bluetooth_off'
  | 'bluetooth_unauthorized'
  | 'bluetooth_unsupported'
  | 'connecting'
  | 'confirming'

export interface HybridCeremonyCallbacks {
  onQrReady: (qrUrl: string) => void
  onStageChange: (stage: HybridCeremonyStage) => void
}

export interface EidComponents {
  nonce: Buffer // 10 bytes
  routingId: Buffer // 3 bytes
  tunnelServerDomainId: number
  tunnelServerDomain: string
}

export function base64UrlEncode(data: Uint8Array): string {
  return Buffer.from(data.buffer, data.byteOffset, data.byteLength).toString('base64url')
}

export function base64UrlDecode(text: string): Buffer {
  return Buffer.from(text, 'base64url')
}

/**
 * Validate that `rpId` is a legal WebAuthn Relying Party ID for `origin`
 * per W3C WebAuthn §5.4.3 (exact host match or registrable-domain suffix match).
 */
export function validateRpId(origin: string, rpId: string | undefined): string {
  let parsed: URL

  try {
    parsed = new URL(origin)
  } catch {
    throw new Error('SecurityError: Invalid origin for WebAuthn request')
  }

  const isLocalhost = parsed.hostname === 'localhost' || parsed.hostname.endsWith('.localhost')

  if (parsed.protocol !== 'https:' && !(parsed.protocol === 'http:' && isLocalhost)) {
    throw new Error('SecurityError: WebAuthn requires a secure context')
  }

  const host = parsed.hostname.toLowerCase().replace(/\.$/, '')
  const candidate = (rpId ?? host).trim().toLowerCase().replace(/\.$/, '')

  if (!candidate || candidate.includes('..') || /[\s/\\:@]/.test(candidate)) {
    throw new Error('SecurityError: Invalid Relying Party ID')
  }

  if (candidate === host) {
    return candidate
  }

  // IP literals cannot use suffix matching.
  if (/^\d{1,3}(\.\d{1,3}){3}$/.test(host) || host.includes(':')) {
    throw new Error('SecurityError: Relying Party ID does not match IP origin')
  }

  // Must be a dot-separated suffix with at least one dot (never a bare TLD).
  if (!candidate.includes('.') || !host.endsWith(`.${candidate}`)) {
    throw new Error(`SecurityError: Relying Party ID "${candidate}" is not valid for origin "${host}"`)
  }

  return candidate
}

/**
 * CTAP 2.2 §11.4.2.1 base-10 QR encoding (7 bytes -> 17 digits, little-endian).
 */
export function bytesToDigits(input: Uint8Array): string {
  const widths = [0, 3, 5, 8, 10, 13, 15, 17] as const
  let out = ''

  for (let offset = 0; offset < input.length; offset += 7) {
    const n = Math.min(7, input.length - offset)
    let v = 0n

    for (let i = n - 1; i >= 0; i--) {
      v = (v << 8n) | BigInt(input[offset + i]!)
    }

    out += v.toString(10).padStart(widths[n]!, '0')
  }

  return out
}

export function digitsToBytes(digits: string): Buffer | null {
  const remWidths: Record<number, number> = { 3: 1, 5: 2, 8: 3, 10: 4, 13: 5, 15: 6 }
  const out: number[] = []
  let i = 0

  while (i + 17 <= digits.length) {
    const chunk = digits.slice(i, i + 17)

    if (!/^\d+$/.test(chunk)) {return null}
    const v = BigInt(chunk)

    if (v >= 1n << 56n) {return null}

    for (let b = 0; b < 7; b++) {
      out.push(Number((v >> BigInt(b * 8)) & 0xffn))
    }

    i += 17
  }

  const rem = digits.length - i

  if (rem > 0) {
    const nBytes = remWidths[rem]

    if (!nBytes) {return null}
    const chunk = digits.slice(i)

    if (!/^\d+$/.test(chunk)) {return null}
    const v = BigInt(chunk)

    if (v >= 1n << BigInt(nBytes * 8)) {return null}

    for (let b = 0; b < nBytes; b++) {
      out.push(Number((v >> BigInt(b * 8)) & 0xffn))
    }
  }

  return Buffer.from(out)
}

export function encodeQrUrl(
  compressedPublicKey: Buffer,
  qrSecret: Buffer,
  kind: HybridRequestKind,
  unixTimestampSec = Math.floor(Date.now() / 1000)
): string {
  if (compressedPublicKey.length !== 33) {
    throw new Error('Expected 33-byte compressed P-256 public key')
  }

  if (qrSecret.length !== 16) {
    throw new Error('Expected 16-byte QR secret')
  }

  const qrMap = new Map<CborKey, CborValue>([
    [0, compressedPublicKey],
    [1, qrSecret],
    [2, ASSIGNED_TUNNEL_DOMAINS.length],
    [3, unixTimestampSec],
    [4, false], // Do not offer persistent device linking
    [5, kind === 'create' ? 'mc' : 'ga']
  ])

  return CABLE_QR_PREFIX + bytesToDigits(encodeCbor(qrMap))
}

/**
 * Chromium `device::cablev2::internal::Derive`:
 * HKDF-SHA256(ikm=secret, salt=nonce, info=uint32_le(type)).
 */
export function deriveCableKey(
  secret: Uint8Array,
  nonce: Uint8Array,
  type: DerivedValueType,
  length: number
): Buffer {
  const info = Buffer.allocUnsafe(4)
  info.writeUInt32LE(type, 0)

  return Buffer.from(crypto.hkdfSync('sha256', secret, nonce, info, length))
}

export function decodeTunnelServerDomain(domainId: number): string | null {
  if (domainId < 0 || domainId > 0xffff) {
    return null
  }

  if (domainId < 256) {
    return ASSIGNED_TUNNEL_DOMAINS[domainId] ?? null
  }

  const prefix = Buffer.from('caBLEv2 tunnel server domain', 'ascii')
  const templ = Buffer.alloc(prefix.length + 3) // 28 + 2 + 1 NUL
  prefix.copy(templ, 0)
  templ.writeUInt16LE(domainId, prefix.length)
  templ[prefix.length + 2] = 0
  const digest = crypto.createHash('sha256').update(templ).digest()
  let result = digest.readBigUInt64LE(0)
  const tldIndex = Number(result & 3n)
  result >>= 2n
  let domain = 'cable.'

  while (result !== 0n) {
    domain += BASE32_CHARS[Number(result & 31n)]
    result >>= 5n
  }

  domain += '.' + HASHED_DOMAIN_TLDS[tldIndex]!

  return domain
}

/**
 * Verify 4-byte HMAC-SHA256 tag and decrypt 16-byte AES-256-ECB caBLE v2 EID.
 */
export function decryptEid(advert: Buffer, eidKey: Buffer): EidComponents | null {
  if (advert.length !== 20 || eidKey.length !== 64) {
    return null
  }

  const aesKey = eidKey.subarray(0, 32)
  const hmacKey = eidKey.subarray(32, 64)
  const ciphertext = advert.subarray(0, 16)
  const tag = advert.subarray(16, 20)

  const expectedTag = crypto.createHmac('sha256', hmacKey).update(ciphertext).digest().subarray(0, 4)

  if (!crypto.timingSafeEqual(expectedTag, tag)) {
    return null
  }

  const decipher = crypto.createDecipheriv('aes-256-ecb', aesKey, null)
  decipher.setAutoPadding(false)
  const plaintext = Buffer.concat([decipher.update(ciphertext), decipher.final()])

  if (plaintext.length !== 16 || plaintext[0] !== 0) {
    return null
  }

  const nonce = Buffer.from(plaintext.subarray(1, 11))
  const routingId = Buffer.from(plaintext.subarray(11, 14))
  const tunnelServerDomainId = plaintext.readUInt16LE(14)
  const tunnelServerDomain = decodeTunnelServerDomain(tunnelServerDomainId)

  if (!tunnelServerDomain) {
    return null
  }

  return { nonce, routingId, tunnelServerDomainId, tunnelServerDomain }
}

/**
 * Encrypt a 16-byte caBLE v2 EID into a 20-byte advert (used in unit tests).
 */
export function encryptEidForTesting(
  nonce: Buffer,
  routingId: Buffer,
  tunnelServerDomainId: number,
  eidKey: Buffer
): Buffer {
  if (nonce.length !== 10 || routingId.length !== 3 || eidKey.length !== 64) {
    throw new Error('Invalid EID test inputs')
  }

  const plaintext = Buffer.alloc(16)
  plaintext[0] = 0
  nonce.copy(plaintext, 1)
  routingId.copy(plaintext, 11)
  plaintext.writeUInt16LE(tunnelServerDomainId, 14)

  const aesKey = eidKey.subarray(0, 32)
  const hmacKey = eidKey.subarray(32, 64)
  const cipher = crypto.createCipheriv('aes-256-ecb', aesKey, null)
  cipher.setAutoPadding(false)
  const ciphertext = Buffer.concat([cipher.update(plaintext), cipher.final()])
  const tag = crypto.createHmac('sha256', hmacKey).update(ciphertext).digest().subarray(0, 4)

  return Buffer.concat([ciphertext, tag])
}

function hkdfSplit(chainingKey: Buffer, ikm: Buffer, outputs: 2 | 3): Buffer[] {
  const raw = Buffer.from(crypto.hkdfSync('sha256', ikm, chainingKey, Buffer.alloc(0), outputs * 32))
  const res: Buffer[] = []

  for (let i = 0; i < outputs; i++) {
    res.push(Buffer.from(raw.subarray(i * 32, (i + 1) * 32)))
  }

  return res
}

function aes256GcmSeal(key: Buffer, nonce: Buffer, plaintext: Buffer, aad: Buffer): Buffer {
  const cipher = crypto.createCipheriv('aes-256-gcm', key, nonce)

  if (aad.length > 0) {cipher.setAAD(aad)}
  const ct = Buffer.concat([cipher.update(plaintext), cipher.final()])
  const tag = cipher.getAuthTag()

  return Buffer.concat([ct, tag])
}

function aes256GcmOpen(key: Buffer, nonce: Buffer, ciphertextWithTag: Buffer, aad: Buffer): Buffer | null {
  if (ciphertextWithTag.length < 16) {return null}
  const ct = ciphertextWithTag.subarray(0, ciphertextWithTag.length - 16)
  const tag = ciphertextWithTag.subarray(ciphertextWithTag.length - 16)

  try {
    const decipher = crypto.createDecipheriv('aes-256-gcm', key, nonce)

    if (aad.length > 0) {decipher.setAAD(aad)}
    decipher.setAuthTag(tag)

    return Buffer.concat([decipher.update(ct), decipher.final()])
  } catch {
    return null
  }
}

/**
 * Post-handshake caBLE v2 AEAD transport crypter (matches Chromium `cablev2::Crypter`).
 */
export class CableCrypter {
  private readSeq = 0
  private writeSeq = 0

  constructor(
    private readonly readKey: Buffer,
    private readonly writeKey: Buffer
  ) {}

  private static makeNonce(seq: number): Buffer {
    if (seq < 0 || seq > MAX_SEQUENCE) {
      throw new Error('caBLE sequence number overflow')
    }

    const nonce = Buffer.alloc(12)
    nonce.writeUInt32BE(seq, 8)

    return nonce
  }

  encrypt(plaintext: Buffer): Buffer {
    const paddedSize =
      (plaintext.length + 1 + CRYPTER_PADDING_GRANULARITY - 1) & ~(CRYPTER_PADDING_GRANULARITY - 1)

    const numZeros = paddedSize - plaintext.length - 1
    const padded = Buffer.alloc(paddedSize)
    plaintext.copy(padded, 0)
    padded[paddedSize - 1] = numZeros
    const nonce = CableCrypter.makeNonce(this.writeSeq++)

    return aes256GcmSeal(this.writeKey, nonce, padded, Buffer.alloc(0))
  }

  decrypt(ciphertext: Buffer): Buffer | null {
    const nonce = CableCrypter.makeNonce(this.readSeq)
    const padded = aes256GcmOpen(this.readKey, nonce, ciphertext, Buffer.alloc(0))

    if (!padded || padded.length === 0) {return null}
    this.readSeq++
    const paddingLen = padded[padded.length - 1]!

    if (paddingLen + 1 > padded.length) {return null}

    return Buffer.from(padded.subarray(0, padded.length - paddingLen - 1))
  }
}

/**
 * Noise `Noise_KNpsk0_P256_AESGCM_SHA256` initiator matching Chromium `device/fido/cable/noise.cc`.
 */
export class NoiseKNpsk0Initiator {
  private ck: Buffer
  private h: Buffer
  private k: Buffer = Buffer.alloc(32)
  private symmetricNonce = 0
  private readonly ephemeral: crypto.ECDH

  constructor(
    private readonly psk: Buffer,
    private readonly localIdentity: crypto.ECDH
  ) {
    this.ck = Buffer.alloc(32)
    Buffer.from(NOISE_KNPSK0_PROTOCOL_NAME, 'ascii').copy(this.ck, 0)
    this.h = Buffer.from(this.ck)
    this.ephemeral = crypto.createECDH('prime256v1')
    this.ephemeral.generateKeys()
  }

  private mixHash(data: Buffer): void {
    this.h = crypto.createHash('sha256').update(this.h).update(data).digest()
  }

  private mixKey(ikm: Buffer): void {
    const [ck, tempK] = hkdfSplit(this.ck, ikm, 2)
    this.ck = ck!
    this.k = tempK!
    this.symmetricNonce = 0
  }

  private mixKeyAndHash(ikm: Buffer): void {
    const [ck, hash, key] = hkdfSplit(this.ck, ikm, 3)
    this.ck = ck!
    this.mixHash(hash!)
    this.k = key!
    this.symmetricNonce = 0
  }

  private nextNoiseNonce(): Buffer {
    // Chromium `device::Noise` places the 32-bit big-endian counter in the FIRST 4 bytes.
    const nonce = Buffer.alloc(12)
    nonce.writeUInt32BE(this.symmetricNonce++, 0)

    return nonce
  }

  private encryptAndHash(plaintext: Buffer): Buffer {
    const ct = aes256GcmSeal(this.k, this.nextNoiseNonce(), plaintext, this.h)
    this.mixHash(ct)

    return ct
  }

  private decryptAndHash(ciphertext: Buffer): Buffer | null {
    const pt = aes256GcmOpen(this.k, this.nextNoiseNonce(), ciphertext, this.h)

    if (pt) {this.mixHash(ciphertext)}

    return pt
  }

  buildInitialMessage(): Buffer {
    // KNpsk0 prologue for QR-initiated handshake: [0x01]
    this.mixHash(Buffer.from([0x01]))
    this.mixHash(this.localIdentity.getPublicKey(null, 'uncompressed'))
    this.mixKeyAndHash(this.psk)

    const ePub = this.ephemeral.getPublicKey(null, 'uncompressed')
    this.mixHash(ePub)
    this.mixKey(ePub)

    const ct = this.encryptAndHash(Buffer.alloc(0))

    return Buffer.concat([ePub, ct])
  }

  processResponse(response: Buffer): { crypter: CableCrypter; handshakeHash: Buffer } | null {
    // 65-byte uncompressed P-256 point + 16-byte GCM tag for empty payload
    if (response.length !== 65 + 16) {
      return null
    }

    const peerPub = response.subarray(0, 65)
    const ct = response.subarray(65)

    let ee: Buffer
    let se: Buffer

    try {
      ee = this.ephemeral.computeSecret(peerPub)
      se = this.localIdentity.computeSecret(peerPub)
    } catch {
      return null
    }

    this.mixHash(peerPub)
    this.mixKey(peerPub)
    this.mixKey(ee)
    this.mixKey(se)

    const pt = this.decryptAndHash(ct)

    if (!pt || pt.length !== 0) {
      return null
    }

    const [writeKey, readKey] = hkdfSplit(this.ck, Buffer.alloc(0), 2)

    return {
      crypter: new CableCrypter(readKey!, writeKey!),
      handshakeHash: Buffer.from(this.h)
    }
  }
}

/**
 * Decode post-handshake CBOR map (supports both revision 1 plain CBOR and
 * revision 0 padded CBOR).
 */
export function decodePostHandshakeMessage(decrypted: Buffer): { protocolRevision: 0 | 1; map: Map<CborKey, CborValue> } | null {
  try {
    const plain = decodeCbor(decrypted)

    if (plain instanceof Map) {
      return { protocolRevision: 1, map: plain }
    }
  } catch {
    // Fall through to revision 0 padded CBOR
  }

  if (decrypted.length >= 2) {
    const pad16 = decrypted.readUInt16LE(decrypted.length - 2)

    if (pad16 + 2 <= decrypted.length) {
      try {
        const val = decodeCbor(decrypted.subarray(0, decrypted.length - pad16 - 2))

        if (val instanceof Map) {
          return { protocolRevision: 0, map: val }
        }
      } catch {
        // Fall through to 8-bit padding
      }
    }
  }

  if (decrypted.length >= 1) {
    const pad8 = decrypted[decrypted.length - 1]!

    if (pad8 + 1 <= decrypted.length) {
      try {
        const val = decodeCbor(decrypted.subarray(0, decrypted.length - pad8 - 1))

        if (val instanceof Map) {
          return { protocolRevision: 0, map: val }
        }
      } catch {
        return null
      }
    }
  }

  return null
}

export function buildClientDataJson(kind: HybridRequestKind, challenge: string, origin: string): Buffer {
  const payload = JSON.stringify({
    type: kind === 'create' ? 'webauthn.create' : 'webauthn.get',
    challenge,
    origin,
    crossOrigin: false
  })

  return Buffer.from(payload, 'utf8')
}

export function encodeCtapGetAssertion(
  rpId: string,
  clientDataHash: Buffer,
  allowCredentials?: HybridDescriptor[],
  userVerification?: 'required' | 'preferred' | 'discouraged'
): Buffer {
  const params = new Map<CborKey, CborValue>([
    [1, rpId],
    [2, clientDataHash]
  ])

  if (allowCredentials && allowCredentials.length > 0) {
    params.set(
      3,
      allowCredentials.map(desc => ({
        id: base64UrlDecode(desc.id),
        type: desc.type || 'public-key'
      }))
    )
  }

  if (userVerification === 'required') {
    params.set(5, { uv: true })
  }

  return Buffer.concat([Buffer.from([CTAP_CMD_GET_ASSERTION]), encodeCbor(params)])
}

export function encodeCtapMakeCredential(
  clientDataHash: Buffer,
  request: HybridCreateRequest,
  validatedRpId: string
): Buffer {
  const rpObj: { id: string; name?: string } = { id: validatedRpId }

  if (request.rp.name) {rpObj.name = request.rp.name}

  const userObj: { id: Uint8Array; name?: string; displayName?: string } = {
    id: base64UrlDecode(request.user.id)
  }

  if (request.user.name) {userObj.name = request.user.name}

  if (request.user.displayName) {userObj.displayName = request.user.displayName}

  const params = new Map<CborKey, CborValue>([
    [1, clientDataHash],
    [2, rpObj],
    [3, userObj],
    [4, request.pubKeyCredParams.map(p => ({ alg: p.alg, type: p.type }))]
  ])

  if (request.excludeCredentials && request.excludeCredentials.length > 0) {
    params.set(
      5,
      request.excludeCredentials.map(desc => ({
        id: base64UrlDecode(desc.id),
        type: desc.type || 'public-key'
      }))
    )
  }

  const options: { rk?: boolean; uv?: boolean } = {}
  const sel = request.authenticatorSelection

  if (sel?.residentKey === 'required' || sel?.residentKey === 'preferred' || sel?.requireResidentKey) {
    options.rk = true
  }

  if (sel?.userVerification === 'required') {
    options.uv = true
  }

  if (Object.keys(options).length > 0) {
    params.set(7, options)
  }

  return Buffer.concat([Buffer.from([CTAP_CMD_MAKE_CREDENTIAL]), encodeCbor(params)])
}

export function decodeCtapGetAssertionResponse(
  ctapBytes: Buffer,
  clientDataJson: Buffer,
  fallbackCredentialId?: string
): HybridGetResponse {
  if (ctapBytes.length < 1) {
    throw new Error('NotAllowedError: Empty CTAP2 assertion response')
  }

  const status = ctapBytes[0]!

  if (status !== CTAP_STATUS_OK) {
    throw new Error(`NotAllowedError: Authenticator returned CTAP error 0x${status.toString(16)}`)
  }

  const decoded = decodeCbor(ctapBytes.subarray(1))

  if (!(decoded instanceof Map)) {
    throw new Error('NotAllowedError: Invalid CTAP2 assertion CBOR payload')
  }

  const credMap = decoded.get(1)
  const authData = decoded.get(2)
  const signature = decoded.get(3)
  const userMap = decoded.get(4)

  if (!(authData instanceof Uint8Array) || !(signature instanceof Uint8Array)) {
    throw new Error('NotAllowedError: Missing authData or signature in CTAP2 assertion')
  }

  let credIdBytes: Uint8Array | null = null

  if (credMap instanceof Map) {
    const id = credMap.get('id')

    if (id instanceof Uint8Array) {
      credIdBytes = id
    }
  }

  const credIdB64 = credIdBytes ? base64UrlEncode(credIdBytes) : fallbackCredentialId

  if (!credIdB64) {
    throw new Error('NotAllowedError: Missing credential ID in CTAP2 assertion')
  }

  let userHandle: string | null = null

  if (userMap instanceof Map) {
    const uid = userMap.get('id')

    if (uid instanceof Uint8Array) {
      userHandle = base64UrlEncode(uid)
    }
  }

  return {
    kind: 'get',
    id: credIdB64,
    rawId: credIdB64,
    type: 'public-key',
    authenticatorAttachment: 'cross-platform',
    response: {
      clientDataJSON: base64UrlEncode(clientDataJson),
      authenticatorData: base64UrlEncode(authData),
      signature: base64UrlEncode(signature),
      userHandle
    }
  }
}

export function decodeCtapMakeCredentialResponse(
  ctapBytes: Buffer,
  clientDataJson: Buffer
): HybridCreateResponse {
  if (ctapBytes.length < 1) {
    throw new Error('NotAllowedError: Empty CTAP2 registration response')
  }

  const status = ctapBytes[0]!

  if (status !== CTAP_STATUS_OK) {
    throw new Error(`NotAllowedError: Authenticator returned CTAP error 0x${status.toString(16)}`)
  }

  const decoded = decodeCbor(ctapBytes.subarray(1))

  if (!(decoded instanceof Map)) {
    throw new Error('NotAllowedError: Invalid CTAP2 registration CBOR payload')
  }

  const fmt = decoded.get(1)
  const authData = decoded.get(2)
  const attStmt = decoded.get(3)

  if (typeof fmt !== 'string' || !(authData instanceof Uint8Array) || !(attStmt instanceof Map)) {
    throw new Error('NotAllowedError: Incomplete CTAP2 MakeCredential response')
  }

  // Extract credentialId from authData: rpIdHash(32) + flags(1) + signCount(4) + aaguid(16) + credIdLen(2) + credId
  if (authData.length < 55) {
    throw new Error('NotAllowedError: Truncated attested credential data')
  }

  const authBuf = Buffer.from(authData.buffer, authData.byteOffset, authData.byteLength)
  const credIdLen = authBuf.readUInt16BE(53)

  if (authBuf.length < 55 + credIdLen) {
    throw new Error('NotAllowedError: Truncated credential ID in authData')
  }

  const credId = authBuf.subarray(55, 55 + credIdLen)
  const credIdB64 = base64UrlEncode(credId)

  const attestationObject = encodeCbor({
    fmt,
    attStmt,
    authData
  })

  return {
    kind: 'create',
    id: credIdB64,
    rawId: credIdB64,
    type: 'public-key',
    authenticatorAttachment: 'cross-platform',
    response: {
      clientDataJSON: base64UrlEncode(clientDataJson),
      authenticatorData: base64UrlEncode(authBuf),
      attestationObject: base64UrlEncode(attestationObject),
      transports: ['hybrid', 'internal']
    }
  }
}

export function resolveCableBleScannerPath(appPath: string): string {
  return path.resolve(appPath, 'dist/native/cable-ble-scanner').replace(/\.asar(?=[/\\])/g, '.asar.unpacked')
}

export interface BleScannerHandle {
  stop: () => void
}

export type BleScannerFactory = (handlers: {
  onState: (state: string) => void
  onAdvert: (advert: Buffer) => void
  onError: (err: Error) => void
}) => BleScannerHandle

export function createMacBleScannerFactory(appPath: string): BleScannerFactory {
  return handlers => {
    const binPath = resolveCableBleScannerPath(appPath)

    if (process.platform !== 'darwin' || !fs.existsSync(binPath)) {
      handlers.onState('unsupported')

      return { stop: () => undefined }
    }

    let child: ChildProcess | null = null

    try {
      child = spawn(binPath, [], { stdio: ['pipe', 'pipe', 'ignore'] })
    } catch (err) {
      handlers.onError(err instanceof Error ? err : new Error(String(err)))

      return { stop: () => undefined }
    }

    let buffer = ''
    child.stdout?.on('data', (chunk: Buffer) => {
      buffer += chunk.toString('utf8')
      let idx = buffer.indexOf('\n')

      while (idx !== -1) {
        const line = buffer.slice(0, idx).trim()
        buffer = buffer.slice(idx + 1)

        if (line) {
          try {
            const parsed = JSON.parse(line) as { type?: string; state?: string; hex?: string }

            if (parsed.type === 'state' && typeof parsed.state === 'string') {
              handlers.onState(parsed.state)
            } else if (parsed.type === 'advert' && typeof parsed.hex === 'string' && parsed.hex.length === 40) {
              handlers.onAdvert(Buffer.from(parsed.hex, 'hex'))
            }
          } catch {
            // Ignore malformed line
          }
        }

        idx = buffer.indexOf('\n')
      }
    })

    child.on('error', err => {
      handlers.onError(err)
    })

    return {
      stop: () => {
        if (!child) {return}
        const proc = child
        child = null

        try {
          proc.stdin?.end()
        } catch {
          // ignore
        }

        try {
          proc.kill('SIGTERM')
        } catch {
          // ignore
        }
      }
    }
  }
}

export interface HybridCeremonyDeps {
  createBleScanner: BleScannerFactory
  createWebSocket?: (url: string, protocol: string) => WebSocket
}

function unwrapCableCtapFrame(
  decrypted: Buffer,
  protocolRevision: 0 | 1
): { action: 'ignore' } | { action: 'shutdown' } | { action: 'ctap'; payload: Buffer } {
  if (protocolRevision < 1) {
    return { action: 'ctap', payload: decrypted }
  }

  if (decrypted.length < 1) {
    return { action: 'ignore' }
  }

  const msgType = decrypted[0]!

  if (msgType === CableMessageType.Shutdown) {
    return { action: 'shutdown' }
  }

  if (msgType !== CableMessageType.CTAP) {
    return { action: 'ignore' }
  }

  return { action: 'ctap', payload: decrypted.subarray(1) }
}

function buildCtapCommand(
  request: HybridWebAuthnRequest,
  clientDataHash: Buffer,
  validatedRpId: string
): Buffer {
  return request.kind === 'create'
    ? encodeCtapMakeCredential(clientDataHash, request, validatedRpId)
    : encodeCtapGetAssertion(
        validatedRpId,
        clientDataHash,
        request.allowCredentials,
        request.userVerification
      )
}

function decodeCtapResponse(
  request: HybridWebAuthnRequest,
  ctapPayload: Buffer,
  clientDataJson: Buffer
): HybridWebAuthnResponse {
  if (request.kind === 'create') {
    return decodeCtapMakeCredentialResponse(ctapPayload, clientDataJson)
  }

  const fallbackId = request.allowCredentials?.length === 1 ? request.allowCredentials[0]!.id : undefined

  return decodeCtapGetAssertionResponse(ctapPayload, clientDataJson, fallbackId)
}

function toRawBuffer(raw: WebSocket.RawData): Buffer {
  if (Buffer.isBuffer(raw)) {
    return raw
  }

  return Array.isArray(raw) ? Buffer.concat(raw) : Buffer.from(raw as ArrayBuffer)
}

/**
 * Execute a full FIDO2 Hybrid (caBLE v2) passkey ceremony.
 * Resolves with a structured WebAuthn response or rejects on abort/timeout/error.
 */
export async function runHybridWebAuthnCeremony(
  request: HybridWebAuthnRequest,
  callbacks: HybridCeremonyCallbacks,
  signal: AbortSignal,
  deps: HybridCeremonyDeps
): Promise<HybridWebAuthnResponse> {
  const validatedRpId =
    request.kind === 'create'
      ? validateRpId(request.origin, request.rp.id)
      : validateRpId(request.origin, request.rpId)

  const clientDataJson = buildClientDataJson(request.kind, request.challenge, request.origin)
  const clientDataHash = crypto.createHash('sha256').update(clientDataJson).digest()

  const localIdentity = crypto.createECDH('prime256v1')
  localIdentity.generateKeys()
  const compressedPub = localIdentity.getPublicKey(null, 'compressed')
  const qrSecret = crypto.randomBytes(16)
  const eidKey = deriveCableKey(qrSecret, Buffer.alloc(0), DerivedValueType.EIDKey, 64)

  const qrUrl = encodeQrUrl(compressedPub, qrSecret, request.kind)
  callbacks.onQrReady(qrUrl)
  callbacks.onStageChange('qr')

  const timeoutMs = Math.min(Math.max(request.timeoutMs ?? 120_000, 15_000), 300_000)

  return new Promise<HybridWebAuthnResponse>((resolve, reject) => {
    let settled = false
    let bleMatched = false
    let ws: WebSocket | null = null
    let scanner: BleScannerHandle | null = null
    let timer: ReturnType<typeof setTimeout> | null = null

    const cleanup = () => {
      if (timer) {
        clearTimeout(timer)
        timer = null
      }

      if (scanner) {
        scanner.stop()
        scanner = null
      }

      if (ws) {
        try {
          ws.close()
        } catch {
          // ignore
        }

        ws = null
      }

      signal.removeEventListener('abort', onAbort)
    }

    const finishOk = (resp: HybridWebAuthnResponse) => {
      if (settled) {return}
      settled = true
      cleanup()
      resolve(resp)
    }

    const finishErr = (err: Error) => {
      if (settled) {return}
      settled = true
      cleanup()
      reject(err)
    }

    const onAbort = () => {
      finishErr(new Error('NotAllowedError: Passkey sign-in was cancelled'))
    }

    if (signal.aborted) {
      onAbort()

      return
    }

    signal.addEventListener('abort', onAbort)

    timer = setTimeout(() => {
      finishErr(new Error('NotAllowedError: Passkey sign-in timed out'))
    }, timeoutMs)

    const startTunnel = (eid: EidComponents) => {
      callbacks.onStageChange('connecting')
      const tunnelId = deriveCableKey(qrSecret, eid.nonce, DerivedValueType.TunnelID, 16)
      const psk = deriveCableKey(qrSecret, eid.nonce, DerivedValueType.PSK, 32)
      const wsUrl = `wss://${eid.tunnelServerDomain}/cable/connect/${eid.routingId.toString('hex').toUpperCase()}/${tunnelId.toString('hex').toUpperCase()}`

      const handshake = new NoiseKNpsk0Initiator(psk, localIdentity)
      let crypter: CableCrypter | null = null
      let protocolRevision: 0 | 1 = 1
      let phase: 'handshake' | 'post_handshake' | 'ctap' = 'handshake'

      const socket = deps.createWebSocket
        ? deps.createWebSocket(wsUrl, CABLE_WS_SUBPROTOCOL)
        : new WebSocket(wsUrl, [CABLE_WS_SUBPROTOCOL])

      ws = socket

      socket.on('open', () => {
        if (settled) {return}
        socket.send(handshake.buildInitialMessage())
      })

      socket.on('message', (raw: WebSocket.RawData) => {
        if (settled) {
          return
        }

        const data = toRawBuffer(raw)

        if (phase === 'handshake') {
          const result = handshake.processResponse(data)

          if (!result) {
            finishErr(new Error('NotAllowedError: caBLE v2 Noise handshake failed'))

            return
          }

          crypter = result.crypter
          phase = 'post_handshake'

          return
        }

        const decrypted = crypter ? crypter.decrypt(data) : null

        if (!decrypted || !crypter) {
          finishErr(new Error('NotAllowedError: Failed to decrypt caBLE message'))

          return
        }

        if (phase === 'post_handshake') {
          const post = decodePostHandshakeMessage(decrypted)

          if (!post) {
            finishErr(new Error('NotAllowedError: Invalid caBLE post-handshake message'))

            return
          }

          protocolRevision = post.protocolRevision
          phase = 'ctap'
          callbacks.onStageChange('confirming')

          const ctapCommand = buildCtapCommand(request, clientDataHash, validatedRpId)

          const framed =
            protocolRevision >= 1
              ? Buffer.concat([Buffer.from([CableMessageType.CTAP]), ctapCommand])
              : ctapCommand

          socket.send(crypter.encrypt(framed))

          return
        }

        const frame = unwrapCableCtapFrame(decrypted, protocolRevision)

        if (frame.action === 'ignore') {
          return
        }

        if (frame.action === 'shutdown') {
          finishErr(new Error('NotAllowedError: Authenticator closed the passkey connection'))

          return
        }

        try {
          finishOk(decodeCtapResponse(request, frame.payload, clientDataJson))
        } catch (err) {
          finishErr(err instanceof Error ? err : new Error(String(err)))
        }
      })

      socket.on('error', err => {
        finishErr(new Error(`NotAllowedError: Passkey tunnel connection failed (${err.message})`))
      })

      socket.on('close', () => {
        if (!settled) {
          finishErr(new Error('NotAllowedError: Passkey tunnel closed before completing sign-in'))
        }
      })
    }

    scanner = deps.createBleScanner({
      onState: state => {
        if (settled || bleMatched) {return}

        if (state === 'poweredOff') {
          callbacks.onStageChange('bluetooth_off')
        } else if (state === 'unauthorized') {
          callbacks.onStageChange('bluetooth_unauthorized')
        } else if (state === 'unsupported') {
          callbacks.onStageChange('bluetooth_unsupported')
        } else if (state === 'poweredOn') {
          callbacks.onStageChange('qr')
        }
      },
      onAdvert: advert => {
        if (settled || bleMatched) {return}
        const eid = decryptEid(advert, eidKey)

        if (!eid) {return}
        bleMatched = true
        scanner?.stop()
        scanner = null
        startTunnel(eid)
      },
      onError: err => {
        if (!settled && !bleMatched) {
          finishErr(new Error(`NotAllowedError: Bluetooth scanner failed (${err.message})`))
        }
      }
    })
  })
}
