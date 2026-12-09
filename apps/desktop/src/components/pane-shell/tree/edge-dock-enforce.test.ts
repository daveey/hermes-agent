import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import { findGroupOfPane, findParentSplit, group, type RootEdge, split } from './model'

const edges: RootEdge[] = ['left', 'right', 'top', 'bottom']
const horizontal = (pos: RootEdge) => pos === 'left' || pos === 'right'
const leading = (pos: RootEdge) => pos === 'left' || pos === 'top'

describe('enforced edge docks across boots', () => {
  beforeAll(async () => {
    await import('./store')
    vi.resetModules()
  })

  beforeEach(() => {
    window.localStorage.clear()
    window.localStorage.setItem('hermes.desktop.agentShell.v1', 'false')
    vi.resetModules()
  })

  async function setup(pos: RootEdge, nested: boolean) {
    const tree = await import('./store')
    const { registry } = await import('@/contrib/registry')
    const workspace = group(['workspace'], { id: 'g-workspace' })

    const anchor = nested
      ? split(horizontal(pos) ? 'column' : 'row', [group(['drawer']), workspace], [2, 7], 'spl-inner')
      : workspace

    const edge = group(['edge'], { id: 'g-edge' })
    const children = leading(pos) ? [edge, anchor] : [anchor, edge]
    const root = split(horizontal(pos) ? 'row' : 'column', children, [3, 11], 'spl-root')

    tree.$layoutTree.set(root)

    for (const id of ['workspace', 'drawer', 'edge']) {
      if (id === 'drawer' && !nested) {
        continue
      }

      registry.register({
        id,
        area: 'panes',
        render: () => null,
        data: id === 'edge'
          ? { placement: 'main', dock: { pane: 'workspace', pos, enforce: true } }
          : { placement: 'main' }
      })
    }

    return { tree, root }
  }

  describe.each(edges)('%s', pos => {
    it.each([false, true])('preserves exact weights and tree identity through five boots (nested anchor: %s)', async nested => {
      const { tree, root } = await setup(pos, nested)
      const weights = [...root.weights]

      for (let boot = 0; boot < 5; boot++) {
        tree.resetEnforcedDocks()
        tree.adoptContributedPanes()
        expect(tree.$layoutTree.get()).toBe(root)
        expect(root.weights).toEqual(weights)
      }
    })

    it.each(['wrong side', 'wrong orientation', 'anchor group', 'different group', 'adjacent stack', 'nonadjacent side'])('re-homes from the %s on the next boot', async location => {
      const { tree } = await setup(pos, true)
      tree.adoptContributedPanes()
      const workspace = group(['workspace'], { id: 'g-workspace' })
      const other = group(['drawer'], { id: 'g-other' })
      const edge = group(['edge'], { id: 'g-edge' })
      const orientation = horizontal(pos) ? 'row' : 'column'
      let dragged

      if (location === 'adjacent stack') {
        edge.panes.push('drawer')
        dragged = split(orientation, leading(pos) ? [edge, workspace] : [workspace, edge], [5, 9])
      } else if (location === 'nonadjacent side') {
        dragged = split(orientation, leading(pos) ? [edge, other, workspace] : [workspace, other, edge], [5, 9, 2])
      } else if (location === 'anchor group' || location === 'different group') {
        const target = location === 'anchor group' ? workspace : other
        target.panes.push('edge')
        dragged = split(orientation, [workspace, other], [5, 9], 'spl-dragged')
      } else {
        const children = leading(pos) ? [workspace, edge] : [edge, workspace]
        dragged = split(location === 'wrong orientation' ? (horizontal(pos) ? 'column' : 'row') : orientation,
          [...children, other], [5, 9, 2], 'spl-dragged')
      }

      tree.$layoutTree.set(dragged)
      // A live drag remains authoritative until the next boot.
      tree.adoptContributedPanes()
      expect(tree.$layoutTree.get()).toBe(dragged)
      tree.resetEnforcedDocks()
      tree.adoptContributedPanes()

      const healed = tree.$layoutTree.get()!
      const from = findGroupOfPane(healed, 'edge')!
      const anchor = findGroupOfPane(healed, 'workspace')!
      const parent = findParentSplit(healed, from.id)!
      expect(from.panes).toEqual(['edge'])
      expect(parent.orientation).toBe(orientation)
      const at = parent.children.findIndex(child => child.id === from.id)
      expect(parent.children[at + (leading(pos) ? 1 : -1)].id).toBe(anchor.id)
      // Repair itself must also settle: subsequent boots never resize it.
      tree.resetEnforcedDocks()
      tree.adoptContributedPanes()
      expect(tree.$layoutTree.get()).toBe(healed)
    })
  })
})
