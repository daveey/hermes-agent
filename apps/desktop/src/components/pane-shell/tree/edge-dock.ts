import { findGroup, findParentSplit, type GroupNode, type LayoutNode, type RootEdge } from './model'

/** A settled edge may border the whole branch containing its anchor, not just
 *  the anchor's leaf (e.g. a right rail beside a workspace + top drawer column).
 *  Re-inserting there would change geometry and discard the user's weights. */
export function isEdgeDocked(tree: LayoutNode, from: GroupNode, anchor: GroupNode, pos: RootEdge): boolean {
  const parent = findParentSplit(tree, from.id)
  const orientation = pos === 'left' || pos === 'right' ? 'row' : 'column'

  if (!parent || parent.orientation !== orientation || from.panes.length !== 1) {
    return false
  }

  const at = parent.children.findIndex(child => child.id === from.id)
  const neighbor = parent.children[at + (pos === 'left' || pos === 'top' ? 1 : -1)]

  return !!neighbor && !!findGroup(neighbor, anchor.id)
}
