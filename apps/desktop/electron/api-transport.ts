/**
 * Shared HTTP transport policy for the Electron main process's Hermes REST
 * helpers (fetchJson / fetchPublicJson / downloadViaTokenToFile).
 *
 * Two concerns live here so they can be unit-tested without Electron:
 *
 * 1. Connection-pooled keep-alive agents. Opening a fresh TCP socket per call
 *    is what produced the burst-traffic ECONNRESET storms (#92976): the
 *    backend closes idle keep-alive sockets and the next write on a reused
 *    raw socket dies with 'socket hang up'. JSON calls and streaming
 *    downloads get SEPARATE pools so a handful of long-lived download
 *    streams can never starve the small, latency-sensitive JSON calls out of
 *    the socket pool.
 *
 * 2. A retry policy that is safe for non-idempotent verbs. A transient
 *    transport error does NOT mean the server didn't process the request —
 *    an ECONNRESET can arrive after the backend already handled a POST
 *    (created the session, submitted the prompt) and merely lost the socket
 *    before the response was read. Blindly retrying every verb double-submits.
 *
 *    The rule implemented by shouldRetryRequest():
 *      - Idempotent verbs (GET / HEAD / OPTIONS) retry on any transient
 *        transport error — replaying them is harmless by definition.
 *      - Non-idempotent verbs (POST / PUT / PATCH / DELETE) retry ONLY when
 *        the request provably never reached the server:
 *          a) connection-establishment failures (ECONNREFUSED, ENOTFOUND,
 *             EAI_AGAIN, EHOSTUNREACH, ENETUNREACH) — no connection means no
 *             request; or
 *          b) a transient error thrown before we started flushing the
 *             request (requestState.bodySent === false).
 *        Anything ambiguous — ECONNRESET / EPIPE / 'socket hang up' after
 *        the body went out — is NOT retried; the error surfaces to the
 *        caller. When in doubt, don't retry a non-idempotent request.
 */

import http from 'node:http'
import https from 'node:https'
import { gunzipSync, inflateSync } from 'node:zlib'

import { rpcPhaseTimer, rpcTransportTimer } from './rpc-phases'

const MAX_DECOMPRESSED_HTTP_BODY_BYTES = 16 * 1024 * 1024

/** Decode an HTTP response buffer to UTF-8, decompressing bounded gzip/deflate bodies. */
function decodeHttpBody(body: Buffer, contentEncoding?: string | string[]): string {
  if (body.length === 0) {
    return ''
  }

  const raw = Array.isArray(contentEncoding) ? contentEncoding[0] : contentEncoding

  const encoding = String(raw || '')
    .split(',')[0]
    .trim()
    .toLowerCase()

  if (encoding === 'gzip' || encoding === 'x-gzip') {
    return gunzipSync(body, { maxOutputLength: MAX_DECOMPRESSED_HTTP_BODY_BYTES }).toString('utf8')
  }

  if (encoding === 'deflate') {
    return inflateSync(body, { maxOutputLength: MAX_DECOMPRESSED_HTTP_BODY_BYTES }).toString('utf8')
  }

  return body.toString('utf8')
}

/** Decode, validate status/content-type, and parse a JSON backend HTTP response. */
function parseJsonHttpResponse(
  url: string,
  res: Pick<http.IncomingMessage, 'headers' | 'statusCode' | 'statusMessage'>,
  chunks: readonly Buffer[]
): unknown {
  const text = decodeHttpBody(Buffer.concat(chunks), res.headers['content-encoding'])
  const statusCode = res.statusCode || 500

  if (statusCode >= 400) {
    throw httpStatusError(res.statusCode, text, res.statusMessage)
  }

  // http.request never follows redirects, so any 3xx is a proxy or scheme/slash bounce.
  if (statusCode >= 300) {
    throw htmlResponseError(url, res.statusCode, res.headers.location)
  }

  if (!text) {
    return null
  }

  const looksHtml = /^\s*<(?:!doctype|html)/i.test(text)
  const contentType = String(res.headers['content-type'] || '')

  if (looksHtml || contentType.includes('text/html')) {
    throw htmlResponseError(url, res.statusCode)
  }

  try {
    return JSON.parse(text)
  } catch {
    throw new Error(`Invalid JSON from ${url} (status ${res.statusCode}): ${text.slice(0, 200)}`)
  }
}

// JSON pool: many small concurrent calls (session lists, config, prompts).
const HTTP_JSON_AGENT = new http.Agent({ keepAlive: true, maxSockets: 50 })
const HTTPS_JSON_AGENT = new https.Agent({ keepAlive: true, maxSockets: 50 })

// Bulk JSON gets its own bounded pool; never consume interactive socket slots.
const HTTP_BULK_AGENT = new http.Agent({ keepAlive: true, maxSockets: 2 })
const HTTPS_BULK_AGENT = new https.Agent({ keepAlive: true, maxSockets: 2 })

// Download pool: few long-lived streaming bodies. Isolated from the JSON pool
// so saturating it with large file downloads can't block interactive calls.
const HTTP_DOWNLOAD_AGENT = new http.Agent({ keepAlive: true, maxSockets: 8 })
const HTTPS_DOWNLOAD_AGENT = new https.Agent({ keepAlive: true, maxSockets: 8 })

// A keep-alive pool can hold a socket whose peer (an SSH forward channel)
// stalled mid-session: it stays open locally but never delivers, so the next
// reuse dies with 'socket hang up' or times out while the backend is healthy
// (#131765). A liveness confirmation asks for `freshSocket`: a one-shot,
// un-pooled agent, so the answer cannot come from a stale pool entry and the
// probe never queues behind bulk JSON traffic. Never use it for bulk calls.
function jsonAgentFor(protocol: string, freshSocket = false, bulk = false) {
  if (freshSocket) {
    return protocol === 'https:'
      ? new https.Agent({ keepAlive: false, maxSockets: 1 })
      : new http.Agent({ keepAlive: false, maxSockets: 1 })
  }

  if (bulk) {
    return protocol === 'https:' ? HTTPS_BULK_AGENT : HTTP_BULK_AGENT
  }

  return protocol === 'https:' ? HTTPS_JSON_AGENT : HTTP_JSON_AGENT
}

/** One fetchJson wire attempt; shared here so negotiation is tested on real HTTP. */
function requestJsonHttp(
  url: string,
  options: http.RequestOptions,
  body: Buffer | undefined,
  timeoutMs: number,
  requestState: { bodySent?: boolean }
): Promise<unknown> {
  return new Promise((resolve, reject) => {
    const parsed = new URL(url)

    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      reject(new Error(`Unsupported Hermes backend URL protocol: ${parsed.protocol}`))

      return
    }

    const client = parsed.protocol === 'https:' ? https : http
    const stopTransport = rpcTransportTimer()

    const req = client.request(
      parsed,
      {
        ...options,
        headers: { 'Accept-Encoding': 'gzip, deflate', ...options.headers }
      },
      res => {
        const chunks: Buffer[] = []
        res.on('error', (error: Error) => { stopTransport(); reject(error) })
        res.on('data', chunk => chunks.push(chunk))
        res.on('end', () => {
          stopTransport()
          const stopDecode = rpcPhaseTimer('response_decode')

          try {
            resolve(parseJsonHttpResponse(url, res, chunks))
          } catch (error) {
            reject(error)
          } finally {
            stopDecode()
          }
        })
      }
    )

    req.on('error', (error: Error) => { stopTransport(); reject(error) })
    req.setTimeout(timeoutMs, () => {
      req.destroy(new Error(`Timed out connecting to Hermes backend after ${timeoutMs}ms`))
    })
    // Preserve retry custody: an ambiguous failure after this point must not
    // replay a write that the server may already have processed.
    requestState.bodySent = true
    req.end(body)
  })
}

/** Per-call options of main.ts's fetchJsonForBackend. */
interface BackendFetchOptions {
  body?: unknown
  freshSocket?: boolean
  method?: string
  profileScoped?: boolean
  timeoutMs?: number
  upload?: unknown
}

function downloadAgentFor(protocol) {
  return protocol === 'https:' ? HTTPS_DOWNLOAD_AGENT : HTTP_DOWNLOAD_AGENT
}

// Close pooled sockets so lingering keep-alive connections can't hold the
// process open (or leak FDs) across quit. Wired to app 'will-quit' in main.ts.
function destroyKeepaliveAgents() {
  for (const agent of [
    HTTP_JSON_AGENT,
    HTTPS_JSON_AGENT,
    HTTP_BULK_AGENT,
    HTTPS_BULK_AGENT,
    HTTP_DOWNLOAD_AGENT,
    HTTPS_DOWNLOAD_AGENT
  ]) {
    agent.destroy()
  }
}

// Transient transport errors: retry MAY be safe (subject to verb gating).
const TRANSIENT_CODES = new Set([
  'ECONNRESET',
  'ECONNREFUSED',
  'EPIPE',
  'ETIMEDOUT',
  'EAI_AGAIN',
  'ENOTFOUND',
  'EHOSTUNREACH',
  'ENETUNREACH'
])

// Errors that prove the request never reached the server: the TCP connection
// (or name resolution) failed outright, so nothing was submitted.
const NEVER_SENT_CODES = new Set(['ECONNREFUSED', 'ENOTFOUND', 'EAI_AGAIN', 'EHOSTUNREACH', 'ENETUNREACH'])

const IDEMPOTENT_METHODS = new Set(['GET', 'HEAD', 'OPTIONS'])

function isIdempotentMethod(method) {
  return IDEMPOTENT_METHODS.has(String(method || 'GET').toUpperCase())
}

function isTransientTransportError(error) {
  if (!error) {
    return false
  }

  if (TRANSIENT_CODES.has(error.code)) {
    return true
  }

  const msg = String(error.message || '')

  return msg.includes('socket hang up') || msg.includes('read ECONNRESET')
}

/**
 * The verb-gated retry decision.
 *
 * @param error        the transport error from the failed attempt
 * @param method       HTTP verb of the request ('GET', 'POST', ...)
 * @param requestState per-attempt state; requestState.bodySent is set true by
 *                     the caller just BEFORE the first byte of the request is
 *                     flushed, so a `false` here proves nothing went out.
 */
function shouldRetryRequest(error, method, requestState: any = {}) {
  if (!isTransientTransportError(error)) {
    return false
  }

  if (isIdempotentMethod(method)) {
    return true
  }

  // Non-idempotent: only when the request provably never reached the server.
  if (NEVER_SENT_CODES.has(error && error.code)) {
    return true
  }

  if (requestState.bodySent === false) {
    return true
  }

  // Ambiguous (reset/hang-up after the body was flushed): the server may have
  // processed it. Surface the error rather than risk a double submit.
  return false
}

/**
 * Run `makeAttempt` with bounded retries under the policy above.
 *
 * `makeAttempt(requestState)` must return a Promise and should set
 * `requestState.bodySent = true` immediately before flushing the request
 * (before the first req.write()/req.end()). Each attempt gets a fresh state
 * object initialized to { bodySent: false }.
 */
async function withRetry(makeAttempt, options: any = {}) {
  const method = String(options.method || 'GET').toUpperCase()
  const maxRetries = Number.isInteger(options.maxRetries) ? options.maxRetries : 2

  const delayFn =
    options.delayFn || (attempt => new Promise(r => setTimeout(r, Math.min(200 * Math.pow(2, attempt), 2000))))

  let lastError

  for (let attempt = 0; attempt <= maxRetries; attempt++) {
    const requestState = { bodySent: false }

    try {
      return await makeAttempt(requestState)
    } catch (error) {
      lastError = error

      if (attempt < maxRetries && shouldRetryRequest(error, method, requestState)) {
        await delayFn(attempt)

        continue
      }

      throw error
    }
  }

  throw lastError
}

/**
 * The one error shape the REST helpers throw for an HTTP >= 400 response.
 *
 * `statusCode` is the structured contract every downstream classifier reads —
 * isGatewayAuthRejection (401/403 → reauth, never retried), isServerSideHttpError
 * (502/503/504 → Cloud-down), ensureNativeAccessToken's dead-refresh-token
 * check — and the "<status>: <body>" message keeps the legacy prefix readers
 * working. fetchJson used to build a bare Error here, so a native-bearer 401
 * reached the boot path as an anonymous transport failure: it was retried,
 * then classified as transient, and the renderer's boot-retry loop flickered
 * the Sign in overlay away (#95701). Shared by fetchJson, fetchPublicJson and
 * the OAuth-session fetch so the three paths cannot drift apart again.
 */
function httpStatusError(statusCode, text, statusMessage?) {
  const status = Number.isInteger(statusCode) && statusCode > 0 ? statusCode : 500
  const detail = String(text || statusMessage || '')
  const error: any = new Error(`${status}: ${detail}`)
  error.statusCode = status

  return error
}

/** Read side of httpStatusError: the HTTP status an error carries, NaN when it carries none. */
function readStatusCode(error: unknown): number {
  return Number(error && typeof error === 'object' ? (error as { statusCode?: unknown }).statusCode : NaN)
}

/**
 * The structured JSON body an httpStatusError carries after its "<status>: "
 * prefix, or null when the body was not a JSON object. NAS answers
 * `{ error: "<code>", ... }` on 4xx, and every reader of that code (the 409
 * org picker, the stale-team fallback) must parse the prefix the same way.
 */
function readJsonErrorBody(error: unknown): null | Record<string, unknown> {
  const message = error instanceof Error ? error.message : ''
  const start = message.indexOf('{')

  if (start < 0) {
    return null
  }

  try {
    const parsed: unknown = JSON.parse(message.slice(start))

    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? (parsed as Record<string, unknown>) : null
  } catch {
    return null
  }
}

/**
 * Error for a JSON endpoint that did not answer JSON. A 2xx HTML body is the
 * SPA index.html for an unregistered /api path, and downstream capability
 * probes (isMissingHealthEndpointError, gateway-rpc) key on the "endpoint is
 * likely missing" wording. A 3xx (callers never follow redirects, whatever
 * the body) is the request being bounced elsewhere: an access proxy sending
 * it to its login page, or a scheme / trailing-slash redirect when the saved
 * URL is off by that much — so it must neither carry that wording nor blame
 * the backend, and it names the Location when the server sent one.
 */
function htmlResponseError(url: string, statusCode: unknown, location?: unknown) {
  const status = Number(statusCode)

  if (status >= 300 && status < 400) {
    const target = typeof location === 'string' && location.trim() ? location.trim() : null

    const hint = isSchemeOrSlashRedirect(url, target)
      ? 'The saved gateway URL differs from the server by scheme or trailing slash; update it to match.'
      : 'This is usually an authentication proxy in front of the gateway; check the saved token and extra gateway headers.'

    return new Error(
      `Expected JSON from ${url} but the request was redirected (status ${statusCode})${target ? ` to ${target}` : ''}. ${hint}`
    )
  }

  return new Error(
    `Expected JSON from ${url} but got HTML (status ${statusCode}). The endpoint is likely missing on the Hermes backend.`
  )
}

function isSchemeOrSlashRedirect(requestUrl: string, location: null | string): boolean {
  if (!location) {
    return false
  }

  try {
    const from = new URL(requestUrl)
    const to = new URL(location, requestUrl)
    const strip = (value: string) => value.replace(/\/+$/, '')

    return (
      from.host === to.host &&
      from.search === to.search &&
      (from.protocol !== to.protocol || from.pathname !== to.pathname) &&
      strip(from.pathname) === strip(to.pathname)
    )
  } catch {
    return false
  }
}

export type { BackendFetchOptions }

export {
  decodeHttpBody,
  destroyKeepaliveAgents,
  downloadAgentFor,
  htmlResponseError,
  httpStatusError,
  isIdempotentMethod,
  isTransientTransportError,
  jsonAgentFor,
  parseJsonHttpResponse,
  readJsonErrorBody,
  readStatusCode,
  requestJsonHttp,
  shouldRetryRequest,
  withRetry
}
