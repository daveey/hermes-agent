import { registry } from '@/contrib/registry'

import { allPaneIds, findGroup, findGroupOfPane, groupLeafIds, insertAtGroup, type LayoutNode } from './model'

/**
 * Adopt panes present in `source` but missing from `target`: each joins the
 * group its source siblings map to in the target (preferring the matching
 * group id, then a group hosting the same placement, then the first leaf).
 * Layout changes never lose panes.
 */
export function adoptMissingPanes(target: LayoutNode, source: LayoutNode): LayoutNode {
  const have = new Set(allPaneIds(target))
  const panes = registry.getArea('panes')
  const placementOf = (paneId: string) =>
    (panes.find(c => c.id === paneId)?.data as { placement?: string } | undefined)?.placement
  let next = target

  for (const paneId of allPaneIds(source)) {
    if (have.has(paneId)) {
      continue
    }

    const sourceGroup = findGroupOfPane(source, paneId)
    const sibling = sourceGroup?.panes.find(p => have.has(p))
    // When Single-tab mode persists `grp-main` holding only a session tile (with
    // `workspace` displaced), `sourceGroup` (`grp-main`) has no sibling in `target`.
    // Falling straight to `groupLeafIds(next)[0]` would stuff `workspace` into
    // `grp-sessions` (the left sidebar), causing subsequent session clicks to
    // hijack the sidebar column. Prefer the matching group id, then a group
    // hosting the same placement, before falling back to the first leaf.
    const sameGroup = sourceGroup && findGroup(next, sourceGroup.id) ? sourceGroup.id : undefined
    const placement = placementOf(paneId)
    const samePlacement = placement
      ? allPaneIds(next).find(id => id !== paneId && placementOf(id) === placement)
      : undefined
    const targetId =
      (sibling ? findGroupOfPane(next, sibling)?.id : undefined) ??
      sameGroup ??
      (samePlacement ? findGroupOfPane(next, samePlacement)?.id : undefined) ??
      groupLeafIds(next)[0]

    if (targetId) {
      // Silent adoption: don't steal the target zone's active tab (logs).
      next = insertAtGroup(next, targetId, paneId, 'center', null, false) ?? next
      have.add(paneId)
    }
  }

  return next
}
