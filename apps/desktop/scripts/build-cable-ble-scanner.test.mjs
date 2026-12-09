import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { describe, expect, it, vi } from 'vitest'

const execFileSync = vi.fn()
vi.mock('node:child_process', () => ({ execFileSync }))

const { buildCableBleScanner } = await import('./build-cable-ble-scanner.mjs')

function withTmp(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cable-ble-'))
  try { return fn(dir) } finally { fs.rmSync(dir, { recursive: true, force: true }) }
}

describe('buildCableBleScanner argv', () => {
  it('compiles a universal Mach-O linking CoreBluetooth on darwin', () => {
    withTmp(distDir => {
      const sysroot = '/tmp/FakeMacOSX.sdk'
      const staging = path.resolve(distDir, `native/cable-ble-scanner.${process.pid}.tmp/cable-ble-scanner`)
      execFileSync.mockImplementationOnce(() => {
        fs.mkdirSync(path.dirname(staging), { recursive: true })
        fs.writeFileSync(staging, 'mach-o')
      })
      const out = buildCableBleScanner({ distDir, platform: 'darwin', sysroot })
      expect(out).toBe(path.resolve(distDir, 'native/cable-ble-scanner'))
      expect(execFileSync).toHaveBeenCalledWith(
        'xcrun',
        expect.arrayContaining(['-framework', 'CoreBluetooth', '-arch', 'arm64', '-arch', 'x86_64']),
        expect.objectContaining({ timeout: 120_000 })
      )
    })
  })

  it('returns null on non-darwin platforms', () => {
    expect(buildCableBleScanner({ distDir: '/tmp', platform: 'linux' })).toBeNull()
  })

  it('scans with services=nil so CTAP 2.2 AD Type 0x16 Service Data adverts are not dropped', () => {
    const src = fs.readFileSync(
      path.resolve(import.meta.dirname, '../electron/native/cable-ble-scanner.m'),
      'utf8'
    )
    expect(src).toContain('scanForPeripheralsWithServices:nil')
    expect(src).not.toMatch(/scanForPeripheralsWithServices:@\[/)
  })
})
