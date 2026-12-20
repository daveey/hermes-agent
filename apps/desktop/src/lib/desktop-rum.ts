import { hermesApi } from '@/api/client'
import { isBrowserHostedDesktop } from '@/lib/platform'
import { desktopRum, setRumSender } from '@/lib/rum'

export { desktopRum }

setRumSender(async events => {
  // Browser API authentication failures may navigate to login. Never let
  // background instrumentation change the visitor's foreground experience.
  if (isBrowserHostedDesktop() || !navigator.onLine) {return}
  await hermesApi({ path: '/api/metrics/rum', method: 'POST', body: { events } })
})

export function installDesktopRum() {
  if (isBrowserHostedDesktop()) {return () => {}}
  const stopTiming = window.hermesDesktop.onApiTiming?.((path, method, seconds) => desktopRum.rpc(path, method, seconds))
  const stopPhases = window.hermesDesktop.onApiPhase?.((phase, seconds) => desktopRum.phase(phase, seconds))
  const rejection = () => desktopRum.error('unhandled_rejection')
  window.addEventListener('unhandledrejection', rejection)
  const timer = window.setInterval(() => { void desktopRum.flush() }, 30_000)

  return () => {
    stopTiming?.()
    stopPhases?.()
    window.clearInterval(timer)
    window.removeEventListener('unhandledrejection', rejection)
  }
}
