#!/usr/bin/env node
// Build-time only: compiles the macOS CoreBluetooth BLE scanner helper for FIDO2 Hybrid (caBLE v2).
import { execFileSync } from 'node:child_process'
import { chmodSync, mkdirSync, renameSync, rmSync } from 'node:fs'
import { basename, dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { macosSysroot, xcrunClangArgv } from './macos-sysroot.mjs'

const script = fileURLToPath(import.meta.url)
const root = resolve(dirname(script), '..')

// `platform` and `sysroot` are injectable so tests can exercise the branches
// without redefining process.platform or shelling out to xcode-select.
export function buildCableBleScanner({
  source = resolve(root, '../..'),
  distDir = resolve(source, 'apps/desktop/dist'),
  platform = process.platform,
  sysroot,
} = {}) {
  if (platform !== 'darwin') return null
  const output = resolve(distDir, 'native/cable-ble-scanner')
  const stagingDir = `${output}.${process.pid}.tmp`
  const staging = join(stagingDir, basename(output))
  mkdirSync(stagingDir, { recursive: true })
  const sdk = sysroot === undefined ? macosSysroot() : sysroot
  try {
    execFileSync('xcrun', [
      ...xcrunClangArgv(sdk),
      '-arch', 'arm64', '-arch', 'x86_64', '-mmacosx-version-min=11.0',
      '-fobjc-arc', '-fblocks', '-O2', '-Wall', '-Wextra',
      '-framework', 'Foundation', '-framework', 'CoreBluetooth',
      resolve(source, 'apps/desktop/electron/native/cable-ble-scanner.m'), '-o', staging,
    ], { stdio: 'inherit', timeout: 120_000 })
    chmodSync(staging, 0o755)
    renameSync(staging, output)
    console.log(`built ${output} (arm64 + x86_64)`)
    return output
  } finally {
    rmSync(stagingDir, { recursive: true, force: true })
  }
}

if (process.argv[1] && resolve(process.argv[1]) === script) {
  const args = process.argv.slice(2)
  if (args.length && (args.length !== 2 || args[0] !== '--out-dir')) {
    throw new Error('Usage: build-cable-ble-scanner.mjs [--out-dir PATH]')
  }
  buildCableBleScanner(args.length ? { distDir: resolve(args[1]) } : {})
}
