// [daveey] Remote connection timing (instant session loads): connect-start, ssh dial, reuse/spawn and the first
// request a new descriptor serves, per scope, as `[remote-timing]` lines in desktop.log. Every answer also feeds the
// shared answer ledger, so a dispatch skips its health probe while the backend answered recently (remote-liveness.ts).
//
// Electron-free; main.ts passes its log sink. Split out of main.ts (its line cap).
import { remoteAnswerLedger } from './remote-liveness'

const remoteFirstRequestPending = new Map<string, { scope: string; startedAt: number }>()

export function startRemoteTiming(scope: string, log: (line: string) => void, now: () => number = Date.now) {
  const startedAt = now()
  log(`[remote-timing] ${scope} connect-start`)

  return {
    sshDialed: () => log(`[remote-timing] ${scope} ssh dial +${now() - startedAt} ms`),
    connected: (result: { alwaysOn?: boolean; baseUrl: string; pid?: number; reused?: boolean }, dialed: boolean) => {
      log(
        `[remote-timing] ${scope} ${result.alwaysOn ? 'reuse always-on' : result.reused ? 'reuse owned' : 'spawn'} ` +
          `pid=${result.pid} ssh=${dialed ? 'dialed' : 'master reused'} +${now() - startedAt} ms`
      )
      remoteFirstRequestPending.set(result.baseUrl, { scope, startedAt })
    }
  }
}

export function noteRemoteAnswer(baseUrl: string, path: string, log: (line: string) => void): void {
  remoteAnswerLedger.recordAnswer(baseUrl)
  const pending = remoteFirstRequestPending.get(baseUrl)

  if (pending) {
    remoteFirstRequestPending.delete(baseUrl)
    log(`[remote-timing] ${pending.scope} first-request ${path} served +${Date.now() - pending.startedAt} ms`)
  }
}

// fetchJsonForBackend's answer tap: a request that resolved proves the backend answered.
export async function withRemoteAnswer<T>(
  baseUrl: string,
  path: string,
  log: (line: string) => void,
  request: Promise<T>
): Promise<T> {
  const answer = await request
  noteRemoteAnswer(baseUrl, path, log)

  return answer
}
