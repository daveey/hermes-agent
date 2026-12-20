/** Request-local diagnostic timing. No IDs, URLs or error text leave main. */
import { AsyncLocalStorage } from 'node:async_hooks'

export type RpcPhase = 'admission' | 'ssh_transport' | 'http_transport' | 'response_decode'
interface TimingContext {
  emit: (phase: RpcPhase, seconds: number) => void
  now: () => number
  ssh: boolean
}
const contexts = new AsyncLocalStorage<TimingContext>()

export function withRpcPhases<T>(emit: TimingContext['emit'], run: () => T, now = () => performance.now()): T {
  return contexts.run({ emit, now, ssh: false }, run)
}

export function rpcPhaseTimer(phase: RpcPhase): () => void {
  const context = contexts.getStore()

  if (!context) {return () => {}}
  const start = context.now()
  let finished = false

  return () => {
    if (finished) {return}
    finished = true

    try { context.emit(phase, (context.now() - start) / 1000) } catch { /* Diagnostics never change transport results. */ }
  }
}

export function withRpcTransport<T>(ssh: boolean, run: () => T): T {
  const context = contexts.getStore()

  return context ? contexts.run({ ...context, ssh }, run) : run()
}

export function rpcTransportTimer(): () => void {
  return rpcPhaseTimer(contexts.getStore()?.ssh ? 'ssh_transport' : 'http_transport')
}
