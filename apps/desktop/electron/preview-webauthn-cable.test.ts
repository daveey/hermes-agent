import crypto from 'node:crypto'

import { describe, expect, it } from 'vitest'
import WebSocket, { WebSocketServer } from 'ws'

import {
  base64UrlDecode,
  base64UrlEncode,
  bytesToDigits,
  CABLE_QR_PREFIX,
  CABLE_WS_SUBPROTOCOL,
  CableCrypter,
  decodeCtapMakeCredentialResponse,
  decodeTunnelServerDomain,
  decryptEid,
  deriveCableKey,
  DerivedValueType,
  digitsToBytes,
  encodeQrUrl,
  encryptEidForTesting,
  resolveCableBleScannerPath,
  runHybridWebAuthnCeremony,
  validateRpId
} from './preview-webauthn-cable'
import { type CborKey, type CborValue, decodeCbor, encodeCbor } from './preview-webauthn-cbor'

/**
 * Minimal Noise_KNpsk0_P256_AESGCM_SHA256 responder (simulating a phone) to
 * verify our initiator's cryptography and framing end-to-end.
 */
function respondToKNpsk0(
  psk: Buffer,
  initiatorIdentityUncompressed: Buffer,
  initialMsg: Buffer
): { response: Buffer; crypter: CableCrypter } {
  const ck0 = Buffer.alloc(32)
  Buffer.from('Noise_KNpsk0_P256_AESGCM_SHA256', 'ascii').copy(ck0, 0)
  let ck: Buffer = ck0
  let h: Buffer = Buffer.from(ck0)
  let k: Buffer = Buffer.alloc(32)
  let symNonce = 0

  const mixHash = (d: Buffer) => {
    h = crypto.createHash('sha256').update(h).update(d).digest()
  }

  const hkdfSplit = (ikm: Buffer, n: 2 | 3) => {
    const raw = Buffer.from(crypto.hkdfSync('sha256', ikm, ck, Buffer.alloc(0), n * 32))

    return Array.from({ length: n }, (_, i) => Buffer.from(raw.subarray(i * 32, (i + 1) * 32)))
  }

  const mixKey = (ikm: Buffer) => {
    const [newCk, tempK] = hkdfSplit(ikm, 2)
    ck = newCk!
    k = tempK!
    symNonce = 0
  }

  const mixKeyAndHash = (ikm: Buffer) => {
    const [newCk, hash, key] = hkdfSplit(ikm, 3)
    ck = newCk!
    mixHash(hash!)
    k = key!
    symNonce = 0
  }

  const nextNonce = () => {
    const nonce = Buffer.alloc(12)
    nonce.writeUInt32BE(symNonce++, 0)

    return nonce
  }

  mixHash(Buffer.from([0x01]))
  mixHash(initiatorIdentityUncompressed)
  mixKeyAndHash(psk)

  const peerE = initialMsg.subarray(0, 65)
  const peerCt = initialMsg.subarray(65)
  mixHash(peerE)
  mixKey(peerE)

  // Decrypt initiator's empty payload
  const dec = crypto.createDecipheriv('aes-256-gcm', k, nextNonce())
  dec.setAAD(h)
  dec.setAuthTag(peerCt.subarray(peerCt.length - 16))
  const pt = Buffer.concat([dec.update(peerCt.subarray(0, peerCt.length - 16)), dec.final()])
  expect(pt.length).toBe(0)
  mixHash(peerCt)

  // Responder ephemeral key
  const respE = crypto.createECDH('prime256v1')
  respE.generateKeys()
  const respPub = respE.getPublicKey(null, 'uncompressed')
  mixHash(respPub)
  mixKey(respPub)
  mixKey(respE.computeSecret(peerE))
  mixKey(respE.computeSecret(initiatorIdentityUncompressed))

  const enc = crypto.createCipheriv('aes-256-gcm', k, nextNonce())
  enc.setAAD(h)
  const respCt = Buffer.concat([enc.update(Buffer.alloc(0)), enc.final(), enc.getAuthTag()])
  mixHash(respCt)

  // Initiator writes with key0, reads with key1 -> responder reads with key0, writes with key1.
  const [initWrite, initRead] = hkdfSplit(Buffer.alloc(0), 2)

  return {
    response: Buffer.concat([respPub, respCt]),
    crypter: new CableCrypter(initWrite!, initRead!)
  }
}

describe('preview-webauthn-cbor', () => {
  it('round-trips canonical CBOR maps, arrays, ints, negative ints, bytes, strings, and booleans', () => {
    const input = new Map<CborKey, CborValue>([
      [5, 'ga'],
      [0, Buffer.from([1, 2, 3, 4])],
      [1, -7],
      [4, false],
      [2, [true, null, 'hello', 1000]]
    ])

    const encoded = encodeCbor(input)
    const decoded = decodeCbor(encoded)
    expect(decoded).toBeInstanceOf(Map)
    const map = decoded as Map<CborKey, CborValue>
    expect(Buffer.from(map.get(0) as Uint8Array)).toEqual(Buffer.from([1, 2, 3, 4]))
    expect(map.get(1)).toBe(-7)
    expect(map.get(4)).toBe(false)
    expect(map.get(5)).toBe('ga')
    expect(map.get(2)).toEqual([true, null, 'hello', 1000])
  })
})

describe('preview-webauthn-cable primitives', () => {
  it('round-trips CTAP 2.2 base-10 QR digit encoding for all chunk remainders', () => {
    for (const len of [0, 1, 2, 3, 4, 5, 6, 7, 8, 13, 14, 65]) {
      const raw = crypto.randomBytes(len)
      const digits = bytesToDigits(raw)
      expect(digits).toMatch(/^\d*$/)
      expect(digitsToBytes(digits)).toEqual(raw)
    }
  })

  it('encodes a valid FIDO:/ QR URL with expected CBOR keys', () => {
    const ecdh = crypto.createECDH('prime256v1')
    ecdh.generateKeys()
    const pub = ecdh.getPublicKey(null, 'compressed')
    const secret = crypto.randomBytes(16)
    const qr = encodeQrUrl(pub, secret, 'get', 1_700_000_000)
    expect(qr.startsWith(CABLE_QR_PREFIX)).toBe(true)
    const bytes = digitsToBytes(qr.slice(CABLE_QR_PREFIX.length))
    expect(bytes).not.toBeNull()
    const map = decodeCbor(bytes!) as Map<CborKey, CborValue>
    expect(Buffer.from(map.get(0) as Uint8Array)).toEqual(pub)
    expect(Buffer.from(map.get(1) as Uint8Array)).toEqual(secret)
    expect(map.get(2)).toBe(2)
    expect(map.get(3)).toBe(1_700_000_000)
    expect(map.get(4)).toBe(false)
    expect(map.get(5)).toBe('ga')
  })

  it('decodes assigned and hashed tunnel server domains', () => {
    expect(decodeTunnelServerDomain(0)).toBe('cable.ua5v.com')
    expect(decodeTunnelServerDomain(1)).toBe('cable.auth.com')
    expect(decodeTunnelServerDomain(2)).toBeNull()
    const hashed = decodeTunnelServerDomain(256)
    expect(hashed).toMatch(/^cable\.[a-z2-7]+\.(com|org|net|info)$/)
  })

  it('decrypts valid caBLE v2 EIDs and rejects tampered adverts', () => {
    const qrSecret = crypto.randomBytes(16)
    const eidKey = deriveCableKey(qrSecret, Buffer.alloc(0), DerivedValueType.EIDKey, 64)
    const nonce = crypto.randomBytes(10)
    const routingId = Buffer.from([0xaa, 0xbb, 0xcc])
    const advert = encryptEidForTesting(nonce, routingId, 0, eidKey)

    const parsed = decryptEid(advert, eidKey)
    expect(parsed).not.toBeNull()
    expect(parsed!.nonce).toEqual(nonce)
    expect(parsed!.routingId).toEqual(routingId)
    expect(parsed!.tunnelServerDomain).toBe('cable.ua5v.com')

    // Flip a bit in the HMAC tag -> rejected
    const tampered = Buffer.from(advert)
    tampered[19]! ^= 0x01
    expect(decryptEid(tampered, eidKey)).toBeNull()
  })

  it('validates Relying Party IDs per W3C WebAuthn rules', () => {
    expect(validateRpId('https://accounts.google.com', 'google.com')).toBe('google.com')
    expect(validateRpId('https://accounts.google.com', 'accounts.google.com')).toBe('accounts.google.com')
    expect(validateRpId('https://accounts.google.com', undefined)).toBe('accounts.google.com')
    expect(validateRpId('http://localhost:3000', 'localhost')).toBe('localhost')
    expect(() => validateRpId('http://example.com', 'example.com')).toThrow(/SecurityError/)
    expect(() => validateRpId('https://evil.example.com', 'google.com')).toThrow(/SecurityError/)
    expect(() => validateRpId('https://accounts.google.com', 'com')).toThrow(/SecurityError/)
  })

  it('rewrites .asar path to .asar.unpacked for cable-ble-scanner', () => {
    expect(resolveCableBleScannerPath('/Applications/Hermes.app/Contents/Resources/app.asar')).toBe(
      '/Applications/Hermes.app/Contents/Resources/app.asar.unpacked/dist/native/cable-ble-scanner'
    )
  })

  it('decodes CTAP2 MakeCredential response including authenticatorData and attestationObject', () => {
    const credId = Buffer.from('new-passkey-cred-id')
    const authData = Buffer.alloc(55 + credId.length)
    authData.writeUInt16BE(credId.length, 53)
    credId.copy(authData, 55)

    const ctapResp = Buffer.concat([
      Buffer.from([0x00]),
      encodeCbor(
        new Map<CborKey, CborValue>([
          [1, 'none'],
          [2, authData],
          [3, new Map<CborKey, CborValue>()]
        ])
      )
    ])

    const clientData = Buffer.from('{"type":"webauthn.create","challenge":"YWJj","origin":"https://example.com"}')
    const decoded = decodeCtapMakeCredentialResponse(ctapResp, clientData)
    expect(decoded.kind).toBe('create')
    expect(decoded.id).toBe(base64UrlEncode(credId))
    expect(base64UrlDecode(decoded.response.authenticatorData)).toEqual(authData)
    const attObj = decodeCbor(base64UrlDecode(decoded.response.attestationObject)) as Map<CborKey, CborValue>
    expect(attObj.get('fmt')).toBe('none')
    expect(Buffer.from(attObj.get('authData') as Uint8Array)).toEqual(authData)
  })
})

describe('runHybridWebAuthnCeremony end-to-end with simulated phone', () => {
  it('completes a GetAssertion ceremony over BLE advert + Noise KNpsk0 + CTAP2', async () => {
    const wss = new WebSocketServer({ port: 0, host: '127.0.0.1' })
    await new Promise<void>(resolve => wss.once('listening', resolve))
    const addr = wss.address() as { port: number }

    let capturedQr = ''
    const stages: string[] = []
    let onAdvertCb: ((advert: Buffer) => void) | null = null

    const credId = Buffer.from('cred-id-google-passkey')
    const fakeAuthData = crypto.randomBytes(37)
    const fakeSig = crypto.randomBytes(64)
    const fakeUserId = Buffer.from('user-123')

    const ac = new AbortController()

    const ceremonyPromise = runHybridWebAuthnCeremony(
      {
        kind: 'get',
        origin: 'https://accounts.google.com',
        rpId: 'google.com',
        challenge: base64UrlEncode(Buffer.from('test-challenge-32-bytes-01234567')),
        userVerification: 'preferred'
      },
      {
        onQrReady: qr => {
          capturedQr = qr
        },
        onStageChange: stage => {
          stages.push(stage)
        }
      },
      ac.signal,
      {
        createBleScanner: handlers => {
          onAdvertCb = handlers.onAdvert

          return { stop: () => undefined }
        },
        createWebSocket: (_url, proto) => {
          expect(proto).toBe(CABLE_WS_SUBPROTOCOL)

          return new WebSocket(`ws://127.0.0.1:${addr.port}`, [proto])
        }
      }
    )

    // Decode the QR code just like a phone camera would
    expect(capturedQr.startsWith(CABLE_QR_PREFIX)).toBe(true)
    const qrMap = decodeCbor(digitsToBytes(capturedQr.slice(CABLE_QR_PREFIX.length))!) as Map<CborKey, CborValue>
    const compressedPeerPub = Buffer.from(qrMap.get(0) as Uint8Array)
    const qrSecret = Buffer.from(qrMap.get(1) as Uint8Array)

    // Decompress initiator identity pubkey using Node ECDH
    const uncompressedPeerPub = crypto.ECDH.convertKey(compressedPeerPub, 'prime256v1', undefined, undefined, 'uncompressed') as Buffer

    const eidKey = deriveCableKey(qrSecret, Buffer.alloc(0), DerivedValueType.EIDKey, 64)
    const nonce = crypto.randomBytes(10)
    const routingId = Buffer.from([0x01, 0x02, 0x03])
    const psk = deriveCableKey(qrSecret, nonce, DerivedValueType.PSK, 32)

    wss.on('connection', socket => {
      let step = 0
      let phoneCrypter: CableCrypter | null = null
      socket.on('message', (raw: Buffer) => {
        if (step === 0) {
          const { response, crypter } = respondToKNpsk0(psk, uncompressedPeerPub, raw)
          phoneCrypter = crypter
          step = 1
          socket.send(response)
          // Send post-handshake message (revision 1 plain CBOR)
          const postHandshake = encodeCbor(new Map<CborKey, CborValue>([[1, Buffer.from([0xa0])]]))
          socket.send(phoneCrypter.encrypt(postHandshake))

          return
        }

        if (step === 1 && phoneCrypter) {
          const decrypted = phoneCrypter.decrypt(raw)!
          expect(decrypted[0]).toBe(1) // MessageType.CTAP
          expect(decrypted[1]).toBe(0x02) // authenticatorGetAssertion
          const reqMap = decodeCbor(decrypted.subarray(2)) as Map<CborKey, CborValue>
          expect(reqMap.get(1)).toBe('google.com')

          // Reply with CTAP2 OK + assertion CBOR
          const respCbor = encodeCbor(
            new Map<CborKey, CborValue>([
              [1, { id: credId, type: 'public-key' }],
              [2, fakeAuthData],
              [3, fakeSig],
              [4, { id: fakeUserId }]
            ])
          )

          const ctapFrame = Buffer.concat([Buffer.from([1, 0x00]), respCbor])
          socket.send(phoneCrypter.encrypt(ctapFrame))
          step = 2
        }
      })
    })

    // Emit matching BLE advert from simulated phone
    onAdvertCb!(encryptEidForTesting(nonce, routingId, 0, eidKey))

    const result = await ceremonyPromise
    wss.close()

    expect(result.kind).toBe('get')
    expect(result.id).toBe(base64UrlEncode(credId))

    if (result.kind === 'get') {
      expect(base64UrlDecode(result.response.authenticatorData)).toEqual(fakeAuthData)
      expect(base64UrlDecode(result.response.signature)).toEqual(fakeSig)
      expect(base64UrlDecode(result.response.userHandle!)).toEqual(fakeUserId)
      const clientData = JSON.parse(base64UrlDecode(result.response.clientDataJSON).toString('utf8'))
      expect(clientData).toEqual({
        type: 'webauthn.get',
        challenge: base64UrlEncode(Buffer.from('test-challenge-32-bytes-01234567')),
        origin: 'https://accounts.google.com',
        crossOrigin: false
      })
    }

    expect(stages).toEqual(['qr', 'connecting', 'confirming'])
  })

  it('aborts cleanly when signal is cancelled', async () => {
    let stopped = false
    const ac = new AbortController()

    const promise = runHybridWebAuthnCeremony(
      {
        kind: 'get',
        origin: 'https://accounts.google.com',
        rpId: 'google.com',
        challenge: 'YWJj'
      },
      {
        onQrReady: () => undefined,
        onStageChange: () => undefined
      },
      ac.signal,
      {
        createBleScanner: () => ({
          stop: () => {
            stopped = true
          }
        })
      }
    )

    ac.abort()
    await expect(promise).rejects.toThrow(/NotAllowedError/)
    expect(stopped).toBe(true)
  })
})
