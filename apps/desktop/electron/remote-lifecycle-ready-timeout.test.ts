import assert from 'node:assert/strict'

import { test } from 'vitest'

import { DEFAULT_READY_TIMEOUT_MS, MIN_READY_TIMEOUT_MS, resolveReadyTimeoutMs } from './remote-lifecycle'

// resolveReadyTimeoutMs (issue #94642): cold-start-tolerant remote budgets
test('honors a valid HERMES_DESKTOP_REMOTE_READY_TIMEOUT_MS override', () => {
  const env = { HERMES_DESKTOP_REMOTE_READY_TIMEOUT_MS: '180000' }
  assert.equal(resolveReadyTimeoutMs(env), 180_000)
})

test('clamps an override below the floor up to the 45s minimum', () => {
  const env = { HERMES_DESKTOP_REMOTE_READY_TIMEOUT_MS: '1000' }
  assert.equal(resolveReadyTimeoutMs(env), MIN_READY_TIMEOUT_MS)
})

test('rounds a fractional override', () => {
  const env = { HERMES_DESKTOP_REMOTE_READY_TIMEOUT_MS: '60000.7' }
  assert.equal(resolveReadyTimeoutMs(env), 60_001)
})

test('falls back to the default for malformed / non-positive overrides', () => {
  for (const bad of ['', 'abc', '0', '-5', 'NaN', undefined]) {
    const env = bad === undefined ? {} : { HERMES_DESKTOP_REMOTE_READY_TIMEOUT_MS: bad }
    assert.equal(
      resolveReadyTimeoutMs(env),
      DEFAULT_READY_TIMEOUT_MS,
      `override ${JSON.stringify(bad)} should fall through to the default`
    )
  }
})
