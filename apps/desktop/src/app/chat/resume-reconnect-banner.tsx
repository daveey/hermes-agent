import { useStore } from '@nanostores/react'
import { useEffect, useState } from 'react'

import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import { en } from '@/i18n/en'

import { $resumeReconnect } from '../session/hooks/use-session-actions/resume-latches'

import type { ThreadLoadingState } from './thread-loading'

export function useResumeThreadLoading(sessionId: string | null, loading: ThreadLoadingState | undefined) {
  const reconnect = useStore($resumeReconnect)

  return reconnect?.sessionId === sessionId ? undefined : loading
}

/** In flow, never over the transcript: a backend outage is not a lost chat. */
export function ResumeReconnectBanner({
  onRetryResume,
  enabled = true,
  sessionId
}: {
  onRetryResume: (sessionId: string) => void
  sessionId: string | null
  enabled?: boolean
}) {
  const { t } = useI18n()
  const copy = t.desktop.resumeReconnect ?? en.desktop.resumeReconnect!
  const reconnect = useStore($resumeReconnect)
  const [now, setNow] = useState(Date.now)
  const visible = enabled && sessionId !== null && reconnect?.sessionId === sessionId

  useEffect(() => {
    if (!visible || reconnect.attempting) {
      return
    }

    const timer = setInterval(() => setNow(Date.now()), 250)

    return () => clearInterval(timer)
  }, [reconnect, visible])

  if (!visible || !sessionId || !reconnect) {
    return null
  }

  const seconds = Math.max(1, Math.ceil(((reconnect.retryAt ?? now) - now) / 1000))

  return (
    <div
      className="flex shrink-0 items-center justify-between gap-3 border-b border-border px-4 py-2 text-sm text-muted-foreground"
      data-testid="resume-reconnect-banner"
    >
      <div>
        <span role="status">{copy.title}</span>{' '}
        <span>
          {reconnect.attempting ? copy.trying : copy.countdown(seconds)} {copy.preserved}
        </span>
      </div>
      <Button disabled={reconnect.attempting} onClick={() => onRetryResume(sessionId)} size="sm" variant="ghost">
        {copy.retryNow}
      </Button>
    </div>
  )
}
