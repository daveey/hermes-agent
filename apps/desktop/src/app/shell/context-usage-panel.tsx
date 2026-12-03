import { compactNumber } from '@hermes/shared'
import { useContext, useMemo } from 'react'

import { Button } from '@/components/ui/button'
import { Codicon } from '@/components/ui/codicon'
import { useI18n } from '@/i18n'
import { openExternalLink } from '@/lib/external-link'
import { Loader2 } from '@/lib/icons'
import { cn } from '@/lib/utils'
import type { ContextBreakdown, ContextUsageCategory, UsageStats } from '@/types/hermes'

import type { CompactConversationAction } from './hooks/use-compact-conversation'
import { StatusbarMenuCloseContext } from './statusbar-controls'

interface ContextUsagePanelProps {
  breakdown: ContextBreakdown | null
  /** Omitted by surfaces that cannot act on the session: numbers only. */
  compact?: CompactConversationAction
  loading: boolean
  usage: UsageStats
}

/** Presentational: the breakdown is fetched by the statusbar (see
 *  `useContextBreakdown`) because the gauge's own label needs it, so the
 *  popover opens with its numbers already in hand. `usage` is the gauge's
 *  merged figure — measured occupancy when the backend has it, the estimate
 *  otherwise — so the header and the bar can never disagree. */
export function ContextUsagePanel({ breakdown, compact, loading, usage }: ContextUsagePanelProps) {
  const { t } = useI18n()
  const copy = t.shell.statusbar.contextUsagePanel
  const contextMax = Math.max(0, usage.context_max ?? 0)
  const contextUsed = Math.max(0, usage.context_used ?? 0)
  const contextPercent = Math.max(0, Math.min(100, Math.round(usage.context_percent ?? 0)))

  const categories = useMemo(
    () =>
      (breakdown?.categories ?? []).map(category => ({
        ...category,
        label: copy.categories[category.id as keyof typeof copy.categories] ?? category.label
      })),
    [breakdown?.categories, copy]
  )

  const segmentTotal = categories.reduce((sum, category) => sum + category.tokens, 0) || contextUsed || 1

  return (
    <div className="flex w-72 flex-col gap-3 p-3 text-[0.75rem]" data-slot="context-usage-panel">
      <div className="flex items-baseline justify-between gap-2">
        <p className="font-medium text-foreground">{copy.title}</p>

        <span className="text-[0.6875rem] text-muted-foreground">
          {copy.tokenSummary(
            `${usage.context_estimated ? '~' : ''}${compactNumber(contextUsed)}`,
            compactNumber(contextMax)
          )}
        </span>
      </div>

      <p className="flex items-center justify-between gap-2 text-[0.6875rem] text-foreground">
        <span>
          {usage.context_estimated ? '~' : ''}
          {copy.percentFull(contextPercent)}
        </span>

        {usage.compressions !== undefined && (
          <span
            className="inline-flex items-center gap-1 text-muted-foreground"
            data-testid="context-panel-compressions"
          >
            <Codicon aria-hidden="true" name="layers" size="0.6875rem" />
            {t.shell.statusbar.compressions(usage.compressions)}
          </span>
        )}
      </p>

      <ContextUsageBar categories={categories} segmentTotal={segmentTotal} />

      <ul className="flex flex-col gap-1.5">
        {categories.map(category => (
          <li className="flex items-center justify-between gap-2" key={category.id}>
            <span className="flex min-w-0 items-center gap-2">
              <span className="size-2 shrink-0 rounded-[2px]" style={{ background: category.color }} />

              <span className="truncate text-muted-foreground">{category.label}</span>
            </span>

            <span className="shrink-0 tabular-nums text-foreground">~{compactNumber(category.tokens)}</span>
          </li>
        ))}
      </ul>

      {loading && !categories.length && <p className="text-[0.6875rem] text-muted-foreground">{copy.loading}</p>}

      {!loading && !categories.length && <p className="text-[0.6875rem] text-muted-foreground">{copy.empty}</p>}

      <ContextSweeperTelemetrySection breakdown={breakdown} usage={usage} />

      {compact && <CompactConversationRow compact={compact} />}
    </div>
  )
}

interface SweeperRow {
  testId: string
  label: string
  value: string
}

function buildSweeperRows(
  breakdown: ContextBreakdown | null,
  usage: UsageStats,
  copy: ReturnType<typeof useI18n>['t']['shell']['statusbar']['contextUsagePanel']['sweeper']
): SweeperRow[] {
  const sweeper = breakdown?.sweeper
  const rows: SweeperRow[] = []
  const sessionReclaimed = Math.max(sweeper?.session_reclaimed ?? 0, usage.compaction_tokens_reclaimed ?? 0)
  if (sessionReclaimed > 0) {
    rows.push({
      testId: 'context-panel-session-reclaimed',
      label: copy.sessionReclaimed,
      value: `~${compactNumber(sessionReclaimed)}`
    })
  }
  if (!sweeper) {
    return rows
  }
  const agy = sweeper.agy_sweeper
  if (agy && agy.sweeps_total > 0) {
    rows.push({
      testId: 'context-panel-sweep-cadence',
      label: copy.sweepCadence,
      value: copy.sweepValue(Math.round(agy.sweep_interval_s), compactNumber(agy.sweeps_total))
    })
  }
  const totalSaved = sweeper.tokens_reclaimed_total + sweeper.rotation_tokens_saved_total
  const totalOps = sweeper.compactions_total + sweeper.rotations_total
  if (totalSaved > 0 || totalOps > 0) {
    rows.push({
      testId: 'context-panel-total-compacted',
      label: copy.totalCompacted,
      value: copy.compactedValue(compactNumber(totalSaved), compactNumber(totalOps))
    })
  }
  const affected = Math.max(sweeper.sessions_affected, agy?.sessions_affected ?? 0)
  if (affected > 0) {
    const staged = agy ? agy.prestaged_handoffs : sweeper.handoffs_prestaged_total
    rows.push({
      testId: 'context-panel-sessions-affected',
      label: copy.sessionsAffected,
      value:
        staged > 0
          ? copy.sessionsStagedValue(compactNumber(affected), compactNumber(staged))
          : compactNumber(affected)
    })
  }
  const maxHits = Math.max(sweeper.session_hits_max, agy?.session_hits_max ?? 0)
  if (maxHits > 0) {
    const avgHits =
      agy && agy.sessions_affected >= sweeper.sessions_affected ? agy.session_hits_avg : sweeper.session_hits_avg
    rows.push({
      testId: 'context-panel-session-hits',
      label: copy.sessionHits,
      value: copy.hitsValue(maxHits, avgHits.toFixed(1))
    })
  }
  return rows
}

function ContextSweeperTelemetrySection({
  breakdown,
  usage
}: {
  breakdown: ContextBreakdown | null
  usage: UsageStats
}) {
  const { t } = useI18n()
  const closeMenu = useContext(StatusbarMenuCloseContext)
  const copy = t.shell.statusbar.contextUsagePanel.sweeper
  const sweeper = breakdown?.sweeper
  const rows = buildSweeperRows(breakdown, usage, copy)

  if (rows.length === 0 && !sweeper?.grafana_url) {
    return null
  }

  return (
    <div
      className="flex flex-col gap-1 border-t border-(--ui-stroke-tertiary) pt-2 text-[0.6875rem]"
      data-slot="context-sweeper-telemetry"
    >
      <div className="flex items-center justify-between gap-2">
        <span className="font-medium text-muted-foreground">{copy.title}</span>

        {sweeper?.grafana_url && (
          <button
            className="inline-flex items-center gap-1 text-muted-foreground transition-colors hover:text-foreground"
            data-testid="context-panel-grafana-link"
            onClick={() => {
              closeMenu()
              openExternalLink(sweeper.grafana_url!)
            }}
            type="button"
          >
            {copy.grafana}
            <Codicon aria-hidden="true" name="link-external" size="0.625rem" />
          </button>
        )}
      </div>

      {rows.map(row => (
        <div className="flex items-center justify-between gap-2" key={row.testId}>
          <span className="text-muted-foreground">{row.label}</span>
          <span className="tabular-nums text-foreground" data-testid={row.testId}>
            {row.value}
          </span>
        </div>
      ))}
    </div>
  )
}

function CompactConversationRow({ compact }: { compact: CompactConversationAction }) {
  const { t } = useI18n()
  const closeMenu = useContext(StatusbarMenuCloseContext)
  const copy = t.shell.statusbar.contextUsagePanel.compact

  return (
    <div className="flex flex-col gap-1.5 border-t border-(--ui-stroke-tertiary) pt-2" data-slot="context-compact">
      <p className="text-[0.6875rem] text-muted-foreground">{compact.busy ? copy.busyHint : copy.hint}</p>

      {compact.pending ? (
        <p
          className="inline-flex items-center gap-1.5 text-[0.6875rem] text-muted-foreground"
          data-testid="context-compact-pending"
        >
          <Loader2 className="size-3 animate-spin" />
          {copy.working}
        </p>
      ) : (
        // Close the dropdown first: left open under the shared confirmation, its
        // modal layer keeps trapping pointer events and the meter cannot reopen.
        <Button
          className="w-full justify-start"
          disabled={compact.busy || compact.unavailable}
          onClick={() => {
            closeMenu()
            compact.onRequest()
          }}
          size="xs"
          type="button"
          variant="ghost"
        >
          <Codicon name="archive" size="0.75rem" />
          {copy.action}
        </Button>
      )}
    </div>
  )
}

/** The statusbar meter's trailing `[bar] N%`, plus a quiet `layers N` once the
 *  live session has compacted — the same glyph the sidebar puts on rows that
 *  came from a compression, so the two read as one idea. Zero stays out of the
 *  meter (every fresh session would carry noise); the panel shows it. */
export function ContextMeterDetail({ bar, compressions }: { bar: string; compressions?: number }) {
  if (!compressions) {
    return bar
  }

  return (
    <span className="inline-flex items-center gap-1.5">
      {bar}
      <span className="inline-flex items-center gap-0.5 tabular-nums" data-testid="context-meter-compressions">
        <Codicon aria-hidden="true" name="layers" size="0.6875rem" />
        {compressions}
      </span>
    </span>
  )
}

function ContextUsageBar({
  categories,
  segmentTotal
}: {
  categories: readonly ContextUsageCategory[]
  segmentTotal: number
}) {
  return (
    <div
      className={cn(
        'flex h-1.5 overflow-hidden rounded-full',
        categories.length ? 'bg-(--ui-stroke-tertiary)' : 'dither bg-(--ui-bg-elevated)'
      )}
      data-slot="context-usage-bar"
    >
      {categories.map(category => (
        <span
          className="h-full min-w-px"
          key={category.id}
          style={{
            background: category.color,
            width: `${(category.tokens / segmentTotal) * 100}%`
          }}
        />
      ))}
    </div>
  )
}
