import { useEffect } from 'react'

import { Button } from '@/components/ui/button'
import { ErrorState } from '@/components/ui/error-state'
import { useI18n } from '@/i18n'
import type { CredentialFailureMetadata } from '@/lib/runtime-readiness'
import {
  closeManualOnboarding,
  type OnboardingContext,
  recheckExhaustedOverlay,
  startManualOnboarding,
  startManualProviderOAuth
} from '@/store/onboarding'
import { setModelPickerOpen } from '@/store/session'

// The backend's clock and this one differ a little: ask slightly after the reset, not on it.
const RESET_RECHECK_SLACK_MS = 2_000
// setTimeout fires at once past 2^31-1 ms: a later reset is waited for in capped steps, with no request.
const MAX_TIMER_MS = 2_147_483_647
// A re-check that leaves the overlay up (still walled, or no answer) is repeated, backing off to the cap.
const RECHECK_RETRY_MS = [15_000, 30_000, 60_000, 120_000, 300_000]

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

    const dueAt = resetAt * 1000 + RESET_RECHECK_SLACK_MS
    let stopped = false
    let attempt = 0
    let timer: number | undefined

    const arm = (wait: number) => {
      timer = window.setTimeout(
        () => {
          if (Date.now() < dueAt) {
            arm(dueAt - Date.now())

            return
          }

          void recheckExhaustedOverlay(ctx)
            .catch(() => true)
            .then(stillUp => {
              if (!stopped && stillUp) {
                arm(RECHECK_RETRY_MS[Math.min(attempt++, RECHECK_RETRY_MS.length - 1)])
              }
            })
        },
        Math.min(Math.max(0, wait), MAX_TIMER_MS)
      )
    }

    arm(dueAt - Date.now())

    return () => {
      stopped = true
      window.clearTimeout(timer)
    }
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
