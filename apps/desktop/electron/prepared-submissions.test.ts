import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { expect, test, vi } from 'vitest'
vi.mock('electron', () => ({ app: {}, ipcMain: {} }))
import { preparedJournal } from './prepared-submissions'

test('acknowledged journal mutations survive reopening with exact payload and origin isolation', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'prepared-journal-'))

  try {
    const origin = 'http://localhost:5174'
    const key = JSON.stringify(['remote', 'profile-a', 'stored-a'])
    const entry = { id: 'id-a', text: 'Ω 👩🏽‍💻 e\u0301\n  []', attachments: [{ id: 'asset', path: '/tmp/Ω' }], params: { session_id: 'live-a' } }
    preparedJournal(dir, origin).update(key, entry)
    preparedJournal(dir, origin).update('other-profile', { id: 'id-b' })
    expect(preparedJournal(dir, origin).read()[key]).toEqual(entry)
    expect(preparedJournal(dir, 'http://other:5174').read()).toEqual({})
    preparedJournal(dir, origin).update(key, null)
    expect(preparedJournal(dir, origin).read()).toEqual({ 'other-profile': { id: 'id-b' } })
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('a corrupt journal is quarantined with its bytes kept, and the origin can send again', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'prepared-journal-'))

  try {
    const origin = 'http://localhost:5174'
    preparedJournal(dir, origin).update('kept', { id: 'id-a' })
    const [file] = fs.readdirSync(dir).map(name => path.join(dir, name))
    fs.writeFileSync(file, '{"kept":{"id":"id-')

    expect(preparedJournal(dir, origin).read()).toEqual({})
    preparedJournal(dir, origin).update('next', { id: 'id-b' })
    expect(preparedJournal(dir, origin).read()).toEqual({ next: { id: 'id-b' } })
    const aside = fs.readdirSync(dir).filter(name => name.includes('.corrupt-'))
    expect(aside.map(name => fs.readFileSync(path.join(dir, name), 'utf8'))).toEqual(['{"kept":{"id":"id-'])
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('bounds journal size by evicting only provably safe entries while preserving uncertain and shared-journal records', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'prepared-journal-cap-'))

  try {
    const journal = preparedJournal(dir, 'http://localhost:5174', 2)
    const groupSend = { event_id: 'evt-1', attempts: 1 }
    const uncertain = { id: 'uncertain', outcome: 'unknown' }
    const refusedOld = { id: 'r1', outcome: 'refused' }
    const refusedNew = { id: 'r2', outcome: 'refused' }

    journal.update('["canonical-group-send-v1","room"]', groupSend)
    journal.update('uncertain-key', uncertain)
    journal.update('r1', refusedOld)
    journal.update('r2', refusedNew)

    // r1 is evicted because it is provably not admitted, while the group send and uncertain entry are preserved.
    expect(journal.read()).toEqual({
      '["canonical-group-send-v1","room"]': groupSend,
      'uncertain-key': uncertain,
      r2: refusedNew
    })

    // compareAndSet with wrong expected does not evict; with matching expected refreshes recency.
    expect(journal.compareAndSet('r2', { id: 'wrong' }, { id: 'r2-nope', outcome: 'refused' }).applied).toBe(false)
    expect(journal.compareAndSet('r2', refusedNew, { id: 'r2-fresh', outcome: 'refused' }).applied).toBe(true)
    journal.update('r3', { id: 'r3', outcome: 'aborted' })
    expect(journal.read()).toEqual({
      '["canonical-group-send-v1","room"]': groupSend,
      'uncertain-key': uncertain,
      r3: { id: 'r3', outcome: 'aborted' }
    })
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})
