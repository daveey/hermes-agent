import { useStore } from '@nanostores/react'
import { type ComponentProps, useMemo } from 'react'

import { Codecs, persistentAtom } from '@/lib/persisted'

import { ownerChatPolicy } from './owner-chats'
import { SidebarSessionsSection } from './sessions-section'

const $backgroundOpen = persistentAtom('hermes.desktop.sidebarBackgroundOpen', true, Codecs.bool)

/** Keep synthetic `kanban_owner_*` pins out of the user's Pinned section:
 *  only active owner chats (with open kanban cards) appear in a collapsible
 *  Background section; idle owner chats stay hidden. */
export function SidebarPinnedAndBackgroundSections(props: ComponentProps<typeof SidebarSessionsSection>) {
  const open = useStore($backgroundOpen)
  const { background, pinned } = useMemo(() => ownerChatPolicy.partition(props.sessions), [props.sessions])

  return (
    <>
      <SidebarSessionsSection {...props} sessions={pinned} sortable={pinned.length > 1} />
      {background.length > 0 && (
        <SidebarSessionsSection
          {...props}
          emptyState={null}
          label="Background"
          labelMeta={background.length}
          onReorderSessions={undefined}
          onToggle={() => $backgroundOpen.set(!open)}
          open={open}
          preserveOrder
          sessions={background}
          sortable={false}
        />
      )}
    </>
  )
}
