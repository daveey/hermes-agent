import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'

interface FailedSendNoticeProps {
  disabled: boolean
  onRetry: () => void
  reason?: string
}

export function FailedSendNotice({ disabled, onRetry, reason }: FailedSendNoticeProps) {
  const { t } = useI18n()

  if (!reason) {
    return null
  }

  return (
    <div
      className="flex items-center justify-between gap-2 rounded-lg border border-destructive/30 px-2 py-1"
      role="alert"
    >
      <div className="min-w-0 text-xs text-destructive">
        <span className="font-medium">{t.desktop.promptFailed}</span>
        <div className="line-clamp-2 break-words" title={reason}>
          {reason}
        </div>
      </div>
      <Button className="h-6 shrink-0 px-2 text-xs" disabled={disabled} onClick={onRetry} type="button" variant="ghost">
        {t.common.retry}
      </Button>
    </div>
  )
}
