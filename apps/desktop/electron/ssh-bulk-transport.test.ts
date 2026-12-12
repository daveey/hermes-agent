import { execFileSync, spawn } from 'node:child_process'
import crypto from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'

import { expect, test } from 'vitest'

import { destroyKeepaliveAgents, jsonAgentFor } from './api-transport'
import { pickLocalPort, SshConnection } from './ssh-connection'

const listen = (server: net.Server | http.Server) =>
  new Promise<number>(resolve =>
    server.listen(0, '127.0.0.1', () => resolve((server.address() as net.AddressInfo).port))
  )

const pause = (ms: number) => new Promise(resolve => setTimeout(resolve, ms))

function get(url: string, bulk = false): Promise<number> {
  const start = performance.now()

  return new Promise((resolve, reject) => {
    const req = http.get(url, { agent: jsonAgentFor('http:', false, bulk) }, res => {
      res.resume()
      res.on('end', () => resolve(performance.now() - start))
      res.on('error', reject)
    })

    req.setTimeout(15_000, () => req.destroy(new Error('fixture HTTP timeout')))
    req.on('error', reject)
  })
}

// Real encrypted SSH streams through a per-TCP FIFO link simulator. No netem,
// root, external hosts, or live credentials. Incompressible bulk prevents the
// intentionally enabled SSH compression from erasing the test's bottleneck.
test.skipIf(process.platform !== 'linux')(
  'bulk SSH stream isolates health under RTT and bandwidth pressure, and on fast links',
  async () => {
    expect(fs.existsSync('/usr/sbin/sshd'), 'install openssh-server for the offline SSH regression').toBe(true)
    // AF_UNIX listener plus OpenSSH suffix must fit 104 bytes; TMPDIR is deep in CI.
    const dir = fs.mkdtempSync(path.join(os.homedir(), '.ssh-bulk-'))
    const sockets = new Set<net.Socket>()
    const timers = new Set<ReturnType<typeof setInterval>>()
    const payload = crypto.randomBytes(2 * 1024 * 1024)

    let bulkStarted = () => {}

    const backend = http.createServer((req, res) => {
      if (req.url?.startsWith('/api/plugins/')) {
        bulkStarted()
        res.end(payload)
      } else {
        res.end('{"ok":true}')
      }
    })

    // Response bytes can still be crossing the shaped link after the origin
    // finishes writing. Do not expire the fixture's HTTP keepalive meanwhile.
    backend.keepAliveTimeout = 60_000
    const remotePort = await listen(backend)
    const sshPort = (await pickLocalPort()) as number
    execFileSync('ssh-keygen', ['-q', '-t', 'ed25519', '-N', '', '-f', path.join(dir, 'key')])
    fs.copyFileSync(path.join(dir, 'key.pub'), path.join(dir, 'authorized_keys'))
    fs.writeFileSync(
      path.join(dir, 'sshd_config'),
      [
        `Port ${sshPort}`,
        'ListenAddress 127.0.0.1',
        `HostKey ${dir}/key`,
        `PidFile ${dir}/pid`,
        `AuthorizedKeysFile ${dir}/authorized_keys`,
        'StrictModes no',
        'UsePAM no',
        'PasswordAuthentication no',
        'KbdInteractiveAuthentication no',
        'AllowTcpForwarding yes'
      ].join('\n')
    )
    const daemon = spawn('/usr/sbin/sshd', ['-D', '-e', '-f', path.join(dir, 'sshd_config')])
    let stderr = ''
    daemon.stderr.on('data', chunk => {
      stderr += chunk
    })
    let shaped = true

    const proxy = net.createServer(client => {
      const upstream = net.connect(sshPort, '127.0.0.1')

      for (const socket of [client, upstream]) {
        sockets.add(socket)
        socket.on('close', () => sockets.delete(socket))
        socket.on('error', () => {
          client.destroy()
          upstream.destroy()
        })
      }

      client.on('data', chunk => {
        if (shaped) {
          setTimeout(() => {
            if (!upstream.destroyed) {
              upstream.write(chunk)
            }
          }, 83)
        } else {
          upstream.write(chunk)
        }
      })
      // Both propagation delay and bounded delivery are per SSH TCP stream.
      let queued = Buffer.alloc(0)

      const timer = setInterval(() => {
        if (!queued.length) {
          return
        }

        const count = shaped ? 16 * 1024 : queued.length
        client.write(queued.subarray(0, count))
        queued = queued.subarray(count)
      }, 20)

      timers.add(timer)
      upstream.on('data', chunk => {
        if (shaped) {
          setTimeout(() => {
            if (!client.destroyed) {
              queued = Buffer.concat([queued, chunk])
            }
          }, 83)
        } else {
          queued = Buffer.concat([queued, chunk])
        }
      })
      upstream.on('close', () => {
        clearInterval(timer)
        timers.delete(timer)
        client.destroy()
      })
    })

    const proxyPort = await listen(proxy)

    const connection = new SshConnection(
      { host: '127.0.0.1', port: proxyPort, user: os.userInfo().username, keyPath: path.join(dir, 'key') },
      {
        controlDir: dir,
        scope: dir,
        // Test-only options via a wrapper keep user known_hosts/config untouched.
        spawnFn: (_command: string, args: string[], opts: Parameters<typeof spawn>[2]) =>
          spawn('ssh', ['-F', '/dev/null', '-o', `UserKnownHostsFile=${dir}/known_hosts`, ...args], opts)
      }
    )

    try {
      await pause(200)

      if (daemon.exitCode !== null) {
        throw new Error(`fixture sshd failed: ${stderr}`)
      }

      await connection.open()
      const localPort = (await pickLocalPort()) as number
      await connection.forward(localPort, remotePort)
      const primary = `http://127.0.0.1:${localPort}`

      const [bulk, sameBulk] = await Promise.all([
        connection.bulkBaseUrl(localPort, remotePort),
        connection.bulkBaseUrl(localPort, remotePort)
      ])

      expect(bulk).toBe(sameBulk)
      expect(bulk).not.toBe(primary)
      expect(connection._bulkForwards.values().next().value?.connection.controlPath).not.toBe(connection.controlPath)

      // Negative control: even a fresh HTTP socket shares the encrypted TCP FIFO.
      let started = new Promise<void>(resolve => {
        bulkStarted = resolve
      })

      let poll = get(`${primary}/api/plugins/large`)
      await started
      await pause(300)
      const sharedMs = await get(`${primary}/api/health`)
      await poll
      expect(sharedMs).toBeGreaterThan(1000)

      started = new Promise<void>(resolve => {
        bulkStarted = resolve
      })
      poll = Promise.all([get(`${bulk}/api/plugins/large`, true), get(`${bulk}/api/plugins/large`, true)]).then(() => 0)
      await started
      await pause(300)
      const isolatedMs = await get(`${primary}/api/health`)
      expect(isolatedMs).toBeLessThan(1000)
      await poll

      // Drain propagation callbacks before changing link speed; otherwise late
      // encrypted chunks could be overtaken by newly unshaped chunks.
      await pause(300)
      destroyKeepaliveAgents()
      shaped = false
      poll = get(`${bulk}/api/plugins/large?fast=1`, true)
      const fastMs = await get(`${primary}/api/health?fast=1`)
      await poll
      expect(fastMs).toBeLessThan(500)
      process.stderr.write(`${JSON.stringify({ sharedMs, isolatedMs, fastMs })}\n`)
      await connection.cancelForward(localPort, remotePort)
      expect(connection._bulkForwards.size).toBe(0)
    } finally {
      destroyKeepaliveAgents()
      await connection.close()

      for (const timer of timers) {
        clearInterval(timer)
      }

      for (const socket of sockets) {
        socket.destroy()
      }

      proxy.close()
      backend.closeAllConnections()
      backend.close()
      daemon.kill('SIGTERM')
      await new Promise<void>(resolve => {
        if (daemon.exitCode !== null) {
          resolve()
        } else {
          daemon.once('exit', () => resolve())
        }
      })
      fs.rmSync(dir, { recursive: true, force: true })
    }
  },
  60_000
)
