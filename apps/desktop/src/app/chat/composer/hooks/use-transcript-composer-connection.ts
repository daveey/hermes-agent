import { useI18n } from '@/i18n'
import { cardIdForWorkingSession, useStoredTranscriptReadOnly } from '@/store/read-only-transcript'

import { useComposerConnection } from './use-composer-connection'

/** Read-only is a transcript policy, not evidence that the gateway disconnected. */
export function useTranscriptComposerConnection(disabled: boolean, profile: null | string | undefined, storedTranscriptId: null | string | undefined, queueScope: null | string = null) {
  const storedSessionId = storedTranscriptId ?? queueScope
  const connection = useComposerConnection(disabled, profile)
  const readOnly = useStoredTranscriptReadOnly(storedSessionId)
  const card = readOnly ? cardIdForWorkingSession(storedSessionId) : null
  const blocked = readOnly && !card
  const { t } = useI18n()
  const copy = blocked ? t.desktop.readOnlyTranscriptSendBlocked : card ? t.desktop.cardSteeringPlaceholder : null

  return {
    ...connection,
    disabled: connection.disabled || blocked,
    inputDisabled: connection.inputDisabled || blocked,
    transcriptPlaceholder: (fallback: string) => copy ?? fallback
  }
}
