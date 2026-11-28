import { useEffect } from 'react'

import { Button } from '@/components/ui/button'
import { ErrorState } from '@/components/ui/error-state'
import { useI18n } from '@/i18n'
import type { CredentialFailureMetadata } from '@/lib/runtime-readiness'
import {
  closeManualOnboarding,
  type OnboardingContext,
  refreshOnboarding,
  startManualOnboarding,
  startManualProviderOAuth
} from '@/store/onboarding'
import { setModelPickerOpen } from '@/store/session'

// The backend's clock and this one differ a little: ask slightly after the reset, not on it.
const RESET_RECHECK_SLACK_MS = 2_000
// setTimeout fires at once past 2^31-1 ms; a later reset re-checks at the cap and holds if still walled.
const MAX_TIMER_MS = 2_147_483_647

export function ExhaustedRecovery({ failure, ctx }: { failure: CredentialFailureMetadata; ctx: OnboardingContext }) {
  const { t } = useI18n()
  const copy = t.onboarding
  const provider = failure.provider || copy.exhaustedProvider

  const reset =
    typeof failure.reset_at === 'number' && Number.isFinite(failure.reset_at) ? new Date(failure.reset_at * 1000) : null

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation()
        closeManualOnboarding()
      }
    }

    window.addEventListener('keydown', onKeyDown)

    return () => window.removeEventListener('keydown', onKeyDown)
  }, [])

  // [daveey] The wall lifts on its own: re-check readiness once it should have, so this overlay
  // gives way then instead of standing until the next launch. A reset nobody reported arms nothing.
  const resetAt = failure.reset_at

  useEffect(() => {
    if (typeof resetAt !== 'number' || !Number.isFinite(resetAt)) {
      return
    }

    const wait = Math.min(Math.max(0, resetAt * 1000 - Date.now()) + RESET_RECHECK_SLACK_MS, MAX_TIMER_MS)
    const timer = window.setTimeout(() => void refreshOnboarding(ctx), wait)

    return () => window.clearTimeout(timer)
  }, [ctx, resetAt])

  return (
    <div className="grid gap-4" role="status">
      <ErrorState description={copy.exhaustedBody} title={copy.exhaustedTitle(provider)} />
      <p className="text-sm text-muted-foreground">
        {reset && !Number.isNaN(reset.getTime())
          ? copy.exhaustedReset(reset.toLocaleString())
          : copy.exhaustedResetUnknown}
      </p>
      <div className="flex flex-wrap gap-2">
        <Button
          onClick={() => {
            closeManualOnboarding()
            setModelPickerOpen(true)
          }}
        >
          {copy.exhaustedChooseModel}
        </Button>
        <Button
          onClick={() =>
            failure.provider
              ? startManualProviderOAuth(failure.provider, ctx.scope ?? ctx.profile)
              : startManualOnboarding(null, ctx.scope ?? ctx.profile)
          }
          variant="outline"
        >
          {copy.exhaustedAddAccount}
        </Button>
        <Button onClick={() => startManualOnboarding(null, ctx.scope ?? ctx.profile)} variant="text">
          {copy.pickDifferentProvider}
        </Button>
      </div>
    </div>
  )
}
