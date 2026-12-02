import { useState } from 'react'

import { useAuroraState } from '@/hooks/use-aurora-state'
import { type AuroraCard, type AuroraClientOptions, cardActions, drawerSections } from '@/lib/aurora-state'

type Tab = 'kanban' | 'blocked' | 'session'

const TABS: { id: Tab; label: string }[] = [
  { id: 'kanban', label: 'Kanban' },
  { id: 'blocked', label: 'Blocked' },
  { id: 'session', label: 'Session' }
]

interface CardRowProps {
  card: AuroraCard
  pending: string | null
  onAction: (action: string, cardId: string) => void
}

function CardRow({ card, pending, onAction }: CardRowProps) {
  return (
    <li className="flex items-center gap-2 border-b border-border/40 px-2 py-1.5 text-sm" data-card-id={card.id}>
      <span className="min-w-0 flex-1 truncate" title={card.title}>
        {card.title || card.id}
      </span>
      <span className="text-xs text-muted-foreground">{card.status}</span>
      {cardActions(card).map(action => (
        <button
          aria-label={`${action} ${card.id}`}
          className="rounded border border-border px-1.5 py-0.5 text-xs capitalize hover:bg-accent disabled:opacity-50"
          disabled={pending === `${action}:${card.id}`}
          key={action}
          onClick={() => onAction(action, card.id)}
          type="button"
        >
          {action}
        </button>
      ))}
    </li>
  )
}

export interface AuroraDrawerProps {
  client: AuroraClientOptions | null
  sessionId?: string
  initialTab?: Tab
}

// Kanban / Blocked / Session drawer backed by the Aurora control plane. Every row shows the
// operator Release and Archive controls unconditionally.
export function AuroraDrawer({ client, sessionId, initialTab = 'kanban' }: AuroraDrawerProps) {
  const [tab, setTab] = useState<Tab>(initialTab)
  const { state, error, pending, act } = useAuroraState(client, sessionId)
  const sections = drawerSections(state, sessionId)

  if (!client?.baseUrl) {
    return <div className="p-3 text-sm text-muted-foreground">Set control_plane.url to show the Aurora board.</div>
  }

  return (
    <section aria-label="Aurora board" className="flex h-full flex-col">
      <div className="flex gap-1 border-b border-border p-1 pr-7" role="tablist">
        {TABS.map(t => (
          <button
            aria-selected={tab === t.id}
            className="rounded px-2 py-1 text-xs aria-selected:bg-accent"
            key={t.id}
            onClick={() => setTab(t.id)}
            role="tab"
            type="button"
          >
            {t.label} ({sections[t.id].length})
          </button>
        ))}
      </div>
      {error && (
        <div className="px-2 py-1 text-xs text-destructive" role="alert">
          {error}
        </div>
      )}
      <ul className="min-h-0 flex-1 overflow-auto" role="tabpanel">
        {sections[tab].map(card => (
          <CardRow card={card} key={card.id} onAction={(a, id) => void act(a, id)} pending={pending} />
        ))}
      </ul>
    </section>
  )
}
