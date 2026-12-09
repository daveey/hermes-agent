import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'

import { renderSync } from '@hermes/ink'
import React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { OverlayState } from '../app/interfaces.js'
import { patchOverlayState, resetOverlayState } from '../app/overlayStore.js'
import { patchUiState, resetUiState } from '../app/uiStore.js'
import { useMainApp } from '../app/useMainApp.js'

let dispose = () => {}

beforeEach(() => {
  vi.useFakeTimers()
  resetUiState()
  resetOverlayState()
})

afterEach(() => {
  dispose()

  dispose = () => {}
  resetOverlayState()
  resetUiState()
  vi.useRealTimers()
})

// Mount the actual title producer, not composeTabTitle with a marker supplied by the test.
// The gateway stays inert: these are renderer-owned titles, not Python title events.
function mount() {
  const gw = Object.assign(new EventEmitter(), {
    attached: true,
    isCanonical: true,
    drain: () => {},
    getLogTail: () => '',
    kill: () => {},
    recordLog: () => {},
    request: vi.fn(() => new Promise(() => {}))
  })

  const stream = () => Object.assign(new PassThrough(), { columns: 80, isTTY: false, rows: 24 })
  const stdout = stream()

  const stdin = Object.assign(new PassThrough(), {
    isTTY: true,
    ref: () => {},
    setRawMode: () => {},
    unref: () => {}
  })

  let output = ''

  stdout.on('data', chunk => {
    output += chunk.toString()
  })

  function Harness() {
    useMainApp(gw as never)

    return null
  }

  const instance = renderSync(<Harness />, {
    patchConsole: false,
    stderr: stream() as never,
    stdin: stdin as never,
    stdout: stdout as never
  })

  dispose = () => {
    instance.unmount()
    instance.cleanup()
  }

  // Inspect raw OSC 1/2 writes: stripping ANSI would erase the contract under test.
  return async (marker: string) => {
    output = ''
    await vi.advanceTimersByTimeAsync(0)
    expect(output).toContain(`\x1b]1;${marker} title contract\x07`)
    expect(output).toContain(`\x1b]2;${marker} title contract · model · /repo\x07`)
  }
}

function setSession(busy = false) {
  patchUiState({
    busy,
    info: { model: 'provider/model', cwd: '/repo' } as never,
    sessionTitle: 'title contract'
  })
}

const prompts = [
  ['approval', { approval: { command: 'example', description: 'Approve example', requestId: 'approval' } }],
  ['clarify', { clarify: { questions: [{ qid: 'q', question: 'Which?', choices: null }], requestId: 'clarify' } }],
  ['sudo', { sudo: { requestId: 'sudo' } }],
  ['secret', { secret: { envVar: 'EXAMPLE', prompt: 'Example secret', requestId: 'secret' } }],
  ['vault unlock', { vaultUnlock: { backend: 'example', displayName: 'Example vault', requestId: 'unlock' } }],
  ['vault save login', { vaultSaveLogin: { origin: 'https://example.com', site: 'Example', requestId: 'save' } }],
  ['vault code', { vaultCode: { hint: 'Example code', site: 'Example', requestId: 'code' } }]
] satisfies Array<[string, Partial<OverlayState>]>

describe('terminal title markers consumed by tab observers', () => {
  it('writes ✓ when idle, ⏳ while busy, and ✓ again when the turn ends', async () => {
    const expectTitle = mount()

    setSession()
    await expectTitle('✓')
    patchUiState({ busy: true })
    await expectTitle('⏳')
    patchUiState({ busy: false })
    await expectTitle('✓')
  })

  it.each(prompts)('%s takes precedence over busy and clears back to ⏳', async (_name, prompt) => {
    const expectTitle = mount()

    setSession(true)
    await expectTitle('⏳')
    patchOverlayState(prompt)
    await expectTitle('⚠')
    resetOverlayState()
    await expectTitle('⏳')
  })
})
