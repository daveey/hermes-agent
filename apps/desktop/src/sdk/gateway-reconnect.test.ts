import { GatewayConnectError } from '@hermes/shared'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { requestWithGatewayReconnect } from './gateway-reconnect'

const disconnected = () => new Error('Hermes gateway connection closed')
const options = { waitForReconnect: true, retryBudgetMs: 1_000 }

beforeEach(() => vi.useFakeTimers())
afterEach(() => {
  expect(vi.getTimerCount()).toBe(0)
  vi.useRealTimers()
})

describe('plugin reconnect policy', () => {
  it('recovers a disconnect with one stable prompt identity without mutating the caller', async () => {
    const request = vi.fn().mockRejectedValueOnce(disconnected()).mockResolvedValue('accepted')
    const params = { session_id: 's', text: 'hello' }
    const result = requestWithGatewayReconnect('prompt.submit', params, undefined, options, request)

    await vi.advanceTimersByTimeAsync(250)
    await expect(result).resolves.toBe('accepted')
    expect(request).toHaveBeenCalledTimes(2)
    const first = request.mock.calls[0]![0]
    expect(first.submission_id).toEqual(expect.any(String))
    expect(request.mock.calls[1]![0]).toEqual(first)
    expect(params).not.toHaveProperty('submission_id')
    expect(request.mock.calls.map(call => call[1])).toEqual([1_000, 750])
  })

  it.each([{ submission_id: 'existing' }, { input_id: 'existing' }])('preserves caller identity %j', async identity => {
    const request = vi.fn().mockRejectedValueOnce(disconnected()).mockResolvedValue('ok')
    const result = requestWithGatewayReconnect('prompt.submit', identity, undefined, options, request)
    await vi.advanceTimersByTimeAsync(250)
    await result
    expect(request.mock.calls.map(call => call[0])).toEqual([identity, identity])
  })

  it('allocates different identities for independent sends', async () => {
    const request = vi.fn().mockResolvedValue('ok')
    await requestWithGatewayReconnect('prompt.submit', {}, undefined, options, request)
    await requestWithGatewayReconnect('prompt.submit', {}, undefined, options, request)
    expect(request.mock.calls[0]![0].submission_id).not.toBe(request.mock.calls[1]![0].submission_id)
  })

  it.each([
    new Error('invalid session'),
    new Error('Could not connect to Hermes gateway'),
    new Error('Could not connect to Hermes gateway (WebSocket error before open)'),
    new GatewayConnectError('arbitrary refusal wording', false),
    new Error('Hermes gateway connection changed; reopen the session'),
    new Error('request timed out after 30s: prompt.submit'),
    Object.assign(disconnected(), { code: -32602 }),
    Object.assign(disconnected(), { status: 401 }),
    Object.assign(disconnected(), { statusCode: 429 }),
    new DOMException('Hermes gateway connection closed', 'AbortError')
  ])('fails fast on terminal errors: %s', async error => {
    const request = vi.fn().mockRejectedValue(error)
    await expect(requestWithGatewayReconnect('prompt.submit', {}, undefined, options, request)).rejects.toBe(error)
    expect(request).toHaveBeenCalledOnce()
  })

  it.each([
    'Hermes gateway is not connected',
    'Hermes gateway connection closed before protocol readiness',
    'Hermes gateway protocol readiness timed out'
  ])('recovers transient readiness failure: %s', async message => {
    const request = vi.fn().mockRejectedValueOnce(new Error(message)).mockResolvedValue('ok')
    const result = requestWithGatewayReconnect('session.resume', {}, undefined, options, request)
    await vi.advanceTimersByTimeAsync(250)
    await expect(result).resolves.toBe('ok')
    expect(request.mock.calls[0]![0]).not.toHaveProperty('submission_id')
  })

  it('uses transport classification rather than matching display wording', async () => {
    const request = vi.fn().mockRejectedValueOnce(new GatewayConnectError('arbitrary transport wording', true)).mockResolvedValue('ok')
    const result = requestWithGatewayReconnect('session.resume', {}, undefined, options, request)
    await vi.advanceTimersByTimeAsync(250)
    await expect(result).resolves.toBe('ok')
    expect(request).toHaveBeenCalledTimes(2)
  })

  it('keeps existing calls fail-fast and identityless unless explicitly opted in', async () => {
    const request = vi.fn().mockRejectedValue(disconnected())
    await expect(requestWithGatewayReconnect('prompt.submit', {}, 99, undefined, request)).rejects.toThrow('connection closed')
    expect(request).toHaveBeenCalledExactlyOnceWith({}, 99)
  })

  it('cancels a backoff and never sends again', async () => {
    const controller = new AbortController()
    const request = vi.fn().mockRejectedValue(disconnected())
    const result = requestWithGatewayReconnect('prompt.submit', {}, undefined, { ...options, signal: controller.signal }, request)
    const assertion = expect(result).rejects.toBe('stop')
    await vi.advanceTimersByTimeAsync(1)
    controller.abort('stop')
    await assertion
    await vi.advanceTimersByTimeAsync(5_000)
    expect(request).toHaveBeenCalledOnce()
    expect(request.mock.calls[0]![2].aborted).toBe(true)
  })

  it('refuses already-aborted work without invoking the transport', async () => {
    const request = vi.fn()
    const signal = AbortSignal.abort('cancelled')
    await expect(requestWithGatewayReconnect('prompt.submit', {}, undefined, { ...options, signal }, request)).rejects.toBe('cancelled')
    expect(request).not.toHaveBeenCalled()
  })

  it.each(['hung', 'disconnected'])('bounds the entire %s operation and cancels its signal', async mode => {
    const request = mode === 'hung' ? vi.fn(() => new Promise(() => {})) : vi.fn().mockRejectedValue(disconnected())
    const result = requestWithGatewayReconnect('prompt.submit', {}, undefined, options, request)
    const assertion = expect(result).rejects.toThrow('reconnect timed out')
    await vi.advanceTimersByTimeAsync(1_000)
    await assertion
    expect(request.mock.calls[0]![2].aborted).toBe(true)
    const count = request.mock.calls.length
    await vi.advanceTimersByTimeAsync(5_000)
    expect(request).toHaveBeenCalledTimes(count)
  })

  it('aborts an in-flight operation and absorbs a late rejection', async () => {
    const controller = new AbortController()
    let reject!: (error: Error) => void
    const request = vi.fn(() => new Promise((_, rej) => { reject = rej }))
    const result = requestWithGatewayReconnect('session.resume', {}, undefined, { ...options, signal: controller.signal }, request)
    const assertion = expect(result).rejects.toBe('stop')
    controller.abort('stop')
    await assertion
    reject(disconnected())
    await vi.advanceTimersByTimeAsync(5_000)
    expect(request).toHaveBeenCalledOnce()
  })

  it.each([0, -1, NaN, Infinity])('rejects invalid retry budget %s', async retryBudgetMs => {
    const request = vi.fn()
    await expect(requestWithGatewayReconnect('session.resume', {}, undefined, { ...options, retryBudgetMs }, request)).rejects.toThrow(RangeError)
    expect(request).not.toHaveBeenCalled()
  })
})
