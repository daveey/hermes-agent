import * as fs from 'node:fs'
import { createServer, type ServerResponse } from 'node:http'
import * as path from 'node:path'

import { type ElectronApplication, expect, test } from '@playwright/test'

import {
  appLogTail,
  coreAppEnv,
  createCoreSandbox,
  launchCoreApp,
  recordWebSockets,
  waitForInteractive,
  writeProviderHome
} from './harness'
import { startScriptedProvider } from './provider'

test('workspace mounts Aurora and uses HTTP/SSE operator actions, not the local board', async () => {
  const provider = await startScriptedProvider()
  const sandbox = createCoreSandbox('aurora')
  const calls: { path: string; auth: string | undefined; body?: Record<string, unknown> }[] = []
  const streams = new Set<ServerResponse>()
  let cursor = 1
  let cards = [{ id: 't_aurora', title: 'Aurora operator card', status: 'blocked', available_actions: ['unblock'] }]
  const snapshot = () => ({ cursor, open_cards: cards, sessions: [] })
  const frame = () => `id: ${cursor}\nevent: snapshot\ndata: ${JSON.stringify(snapshot())}\n\n`

  const server = createServer(async (req, res) => {
    res.setHeader('Access-Control-Allow-Origin', '*')
    res.setHeader('Access-Control-Allow-Headers', 'Authorization, Content-Type, Last-Event-ID')
    res.setHeader('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')

    if (req.method === 'OPTIONS') {
      res.writeHead(204).end()

      return
    }

    const call = {
      path: req.url ?? '',
      auth: req.headers.authorization,
      body: undefined as Record<string, unknown> | undefined
    }

    calls.push(call)

    if (req.headers.authorization !== 'Bearer sandbox-aurora-token') {
      res.writeHead(401).end()

      return
    }

    if (req.url === '/v1/state/stream') {
      res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' })
      streams.add(res)
      req.on('close', () => streams.delete(res))
      res.write(frame())

      return
    }

    if (req.url === '/v1/state/actions') {
      const chunks: Buffer[] = []

      for await (const chunk of req) {
        chunks.push(Buffer.from(chunk))
      }

      call.body = JSON.parse(Buffer.concat(chunks).toString()) as Record<string, unknown>
      cursor++

      if (call.body.action === 'archive') {
        cards = []
      }

      res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ ok: true, state: snapshot() }))

      return
    }

    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(snapshot()))
  })

  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve))
  const address = server.address()

  if (!address || typeof address === 'string') {
    throw new Error('Aurora fixture did not bind')
  }

  writeProviderHome(
    sandbox.hermesHome,
    provider.url,
    `control_plane:\n  url: http://127.0.0.1:${address.port}\n  token_env: AURORA_DESKTOP_TEST_TOKEN\n`
  )
  fs.appendFileSync(path.join(sandbox.hermesHome, '.env'), 'AURORA_DESKTOP_TEST_TOKEN=sandbox-aurora-token\n')
  let app: ElectronApplication | undefined

  try {
    const launched = await launchCoreApp(coreAppEnv(sandbox))
    app = launched.app
    const page = launched.page
    const ws = recordWebSockets(page)
    await waitForInteractive(app, page)
    const board = page.getByRole('region', { name: 'Aurora board' })
    await expect(board).toBeVisible()
    await board.getByRole('tab', { name: /Blocked/ }).click()
    await expect(board.getByText('Aurora operator card')).toBeVisible()
    await expect.poll(() => streams.size).toBe(1)
    cursor++
    cards = [{ ...cards[0], title: 'Updated over SSE' }]

    for (const stream of streams) {
      stream.write(frame())
    }

    await expect(board.getByText('Updated over SSE')).toBeVisible()

    for (const action of ['release', 'unblock', 'archive']) {
      await board.getByRole('button', { name: `${action} t_aurora` }).click()
      await expect.poll(() => calls.filter(call => call.body?.action === action).length).toBe(1)
    }

    await expect(board.getByText('Updated over SSE')).toHaveCount(0)
    expect(calls.filter(call => call.body).map(call => call.body)).toEqual(
      ['release', 'unblock', 'archive'].map(action => ({ action, card_id: 't_aurora', actor: 'desktop', note: null }))
    )
    expect(calls.every(call => call.auth === 'Bearer sandbox-aurora-token')).toBe(true)
    expect(ws.sent.filter(call => /^(kanban|board)(\.|$)/i.test(call.method))).toEqual([])
    expect(fs.existsSync(path.join(sandbox.hermesHome, 'kanban', 'default.db'))).toBe(false)
  } catch (error) {
    if (app) {
      console.error(appLogTail(app))
    }

    throw error
  } finally {
    await app?.close()
    sandbox.cleanup()
    await provider.close()

    for (const stream of streams) {
      stream.end()
    }

    server.closeAllConnections()
    await new Promise<void>(resolve => server.close(() => resolve()))
  }
})
