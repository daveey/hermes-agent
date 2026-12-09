/**
 * Minimal deterministic CBOR (RFC 8949 / CTAP2 canonical encoding) encoder and
 * decoder for FIDO2 Hybrid (caBLE v2) QR codes and CTAP2 commands/responses.
 *
 * Zero external dependencies — operates directly on Node `Buffer` / `Uint8Array`.
 */

export type CborKey = number | string
export type CborValue =
  | null
  | boolean
  | number
  | bigint
  | Uint8Array
  | string
  | CborValue[]
  | Map<CborKey, CborValue>
  | { [key: string]: CborValue }

function writeMajorAndArg(major: number, value: number | bigint): Buffer {
  const high = (major & 0x07) << 5
  const big = typeof value === 'bigint' ? value : BigInt(value)

  if (big < 0n) {
    throw new RangeError(`CBOR argument must be non-negative: ${big}`)
  }

  if (big < 24n) {
    return Buffer.from([high | Number(big)])
  }

  if (big <= 0xffn) {
    return Buffer.from([high | 24, Number(big)])
  }

  if (big <= 0xffffn) {
    const buf = Buffer.allocUnsafe(3)
    buf[0] = high | 25
    buf.writeUInt16BE(Number(big), 1)

    return buf
  }

  if (big <= 0xffffffffn) {
    const buf = Buffer.allocUnsafe(5)
    buf[0] = high | 26
    buf.writeUInt32BE(Number(big), 1)

    return buf
  }

  const buf = Buffer.allocUnsafe(9)
  buf[0] = high | 27
  buf.writeBigUInt64BE(big, 1)

  return buf
}

/**
 * CTAP2 canonical map-key comparator:
 * Compare encoded key bytes first by length (shorter first), then lexicographically.
 * (CTAP2 §6 / RFC 7049 §3.9 canonical CBOR ordering.)
 */
function compareEncodedKeys(a: Buffer, b: Buffer): number {
  if (a.length !== b.length) {
    return a.length - b.length
  }

  return Buffer.compare(a, b)
}

function encodeCborMapEntries(pairs: Iterable<[CborKey, CborValue]>): Buffer {
  const entries: Array<{ keyBytes: Buffer; valBytes: Buffer }> = []

  for (const [k, v] of pairs) {
    if (v === undefined) {
      continue
    }

    entries.push({ keyBytes: encodeCbor(k), valBytes: encodeCbor(v) })
  }

  entries.sort((a, b) => compareEncodedKeys(a.keyBytes, b.keyBytes))
  const parts = [writeMajorAndArg(5, entries.length)]

  for (const entry of entries) {
    parts.push(entry.keyBytes, entry.valBytes)
  }

  return Buffer.concat(parts)
}

function encodeCborInteger(value: bigint | number): Buffer {
  if (typeof value === 'number' && !Number.isInteger(value)) {
    throw new RangeError(`Unsupported non-integer CBOR number: ${value}`)
  }

  const big = typeof value === 'bigint' ? value : BigInt(value)

  return big >= 0n ? writeMajorAndArg(0, big) : writeMajorAndArg(1, -1n - big)
}

export function encodeCbor(value: CborValue): Buffer {
  if (value === null) {
    return Buffer.from([0xf6])
  }

  if (typeof value === 'boolean') {
    return Buffer.from([value ? 0xf5 : 0xf4])
  }

  if (typeof value === 'number' || typeof value === 'bigint') {
    return encodeCborInteger(value)
  }

  if (value instanceof Uint8Array) {
    const bytes = Buffer.isBuffer(value) ? value : Buffer.from(value.buffer, value.byteOffset, value.byteLength)

    return Buffer.concat([writeMajorAndArg(2, bytes.length), bytes])
  }

  if (typeof value === 'string') {
    const utf8 = Buffer.from(value, 'utf8')

    return Buffer.concat([writeMajorAndArg(3, utf8.length), utf8])
  }

  if (Array.isArray(value)) {
    return Buffer.concat([writeMajorAndArg(4, value.length), ...value.map(item => encodeCbor(item))])
  }

  if (value instanceof Map) {
    return encodeCborMapEntries(value.entries())
  }

  if (typeof value === 'object') {
    return encodeCborMapEntries(Object.entries(value))
  }

  throw new TypeError(`Unsupported CBOR value type: ${typeof value}`)
}

class CborReader {
  private offset = 0
  private readonly buf: Buffer

  constructor(data: Uint8Array) {
    this.buf = Buffer.isBuffer(data) ? data : Buffer.from(data.buffer, data.byteOffset, data.byteLength)
  }

  get remaining(): number {
    return this.buf.length - this.offset
  }

  private readByte(): number {
    if (this.offset >= this.buf.length) {
      throw new Error('Unexpected end of CBOR input')
    }

    return this.buf[this.offset++]!
  }

  private readSlice(length: number): Buffer {
    if (length < 0 || this.offset + length > this.buf.length) {
      throw new Error('Unexpected end of CBOR slice')
    }

    const slice = this.buf.subarray(this.offset, this.offset + length)
    this.offset += length

    return Buffer.from(slice)
  }

  private readArg(additional: number): number {
    if (additional < 24) {
      return additional
    }

    if (additional === 24) {
      return this.readByte()
    }

    if (additional === 25) {
      const s = this.readSlice(2)

      return s.readUInt16BE(0)
    }

    if (additional === 26) {
      const s = this.readSlice(4)

      return s.readUInt32BE(0)
    }

    if (additional === 27) {
      const s = this.readSlice(8)
      const big = s.readBigUInt64BE(0)

      if (big > BigInt(Number.MAX_SAFE_INTEGER)) {
        throw new RangeError(`CBOR uint64 exceeds safe integer range: ${big}`)
      }

      return Number(big)
    }

    throw new Error(`Unsupported CBOR additional info: ${additional}`)
  }

  readValue(): CborValue {
    const initial = this.readByte()
    const major = initial >> 5
    const additional = initial & 0x1f

    switch (major) {
      case 0:
        return this.readArg(additional)

      case 1:
        return -1 - this.readArg(additional)
      case 2: {
        const len = this.readArg(additional)

        return this.readSlice(len)
      }

      case 3: {
        const len = this.readArg(additional)

        return this.readSlice(len).toString('utf8')
      }

      case 4: {
        const len = this.readArg(additional)
        const arr: CborValue[] = []

        for (let i = 0; i < len; i++) {
          arr.push(this.readValue())
        }

        return arr
      }

      case 5: {
        const len = this.readArg(additional)
        const map = new Map<CborKey, CborValue>()

        for (let i = 0; i < len; i++) {
          const key = this.readValue()

          if (typeof key !== 'number' && typeof key !== 'string') {
            throw new Error(`Unsupported CBOR map key type: ${typeof key}`)
          }

          map.set(key, this.readValue())
        }

        return map
      }

      case 6: {
        // CBOR tag — skip tag number and return tagged value.
        this.readArg(additional)

        return this.readValue()
      }

      case 7: {
        if (additional === 20) {return false}

        if (additional === 21) {return true}

        if (additional === 22 || additional === 23) {return null}
        throw new Error(`Unsupported CBOR simple value: ${additional}`)
      }

      default:
        throw new Error(`Unsupported CBOR major type: ${major}`)
    }
  }
}

export function decodeCbor(data: Uint8Array): CborValue {
  const reader = new CborReader(data)
  const value = reader.readValue()

  if (reader.remaining !== 0) {
    throw new Error(`Trailing CBOR bytes: ${reader.remaining}`)
  }

  return value
}
