/** Time the actual preload round trip, including main-process queueing and decode. */
export function createApiTiming(now = () => performance.now()) {
  let observer: ((path: string, method: string, seconds: number) => void) | undefined

  return {
    subscribe(callback: NonNullable<typeof observer>) {
      observer = callback

      return () => { if (observer === callback) {observer = undefined} }
    },
    async run<T>(request: { path: string; method?: string }, invoke: () => Promise<T>): Promise<T> {
      const start = now()

      try {
        return await invoke()
      } finally {
        // The observer is optional best-effort telemetry, never part of the result.
        try { observer?.(request.path, request.method ?? 'GET', (now() - start) / 1000) } catch { /* Telemetry must not change transport semantics. */ }
      }
    }
  }
}
