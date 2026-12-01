import { afterEach, describe, expect, it } from 'vitest'

import { registry } from '@/contrib/registry'
import { $tabStripDefault } from '@/store/tabstrip-prefs'

import { findGroupOfPane, group, split } from './model'
import { $layoutTree, declareDefaultTree, revealTreePane } from './store'

describe('declareDefaultTree / adoptMissingPanes', () => {
  const disposers: Array<() => void> = []

  afterEach(() => {
    disposers.splice(0).forEach(fn => fn())
    $tabStripDefault.set('single')
    $layoutTree.set(null)
  })

  it('under Single mode, never stuffs displaced workspace into grp-sessions and reveals it into grp-main', () => {
    disposers.push(
      registry.register({ id: 'sessions', area: 'panes', title: 'Sessions', data: { placement: 'left' } }),
      registry.register({ id: 'workspace', area: 'panes', title: 'Workspace', data: { placement: 'main' } }),
      registry.register({ id: 'session-tile:s1', area: 'panes', title: 'S1', data: { placement: 'main' } })
    )

    $tabStripDefault.set('single')
    $layoutTree.set(
      split('row', [
        group(['sessions'], { id: 'grp-sessions', active: 'sessions' }),
        group(['session-tile:s1'], { id: 'grp-main', active: 'session-tile:s1' })
      ])
    )

    const defaultTree = split('row', [
      group(['sessions'], { id: 'grp-sessions', active: 'sessions' }),
      group(['workspace'], { id: 'grp-main', active: 'workspace' })
    ])

    declareDefaultTree(defaultTree)

    // Left sidebar must remain untouched (workspace must NOT land in grp-sessions).
    expect(findGroupOfPane($layoutTree.get()!, 'sessions')?.panes).toEqual(['sessions'])

    // Revealing workspace restores it into grp-main, displacing session-tile:s1 there.
    revealTreePane('workspace')
    const tree = $layoutTree.get()!
    expect(findGroupOfPane(tree, 'workspace')?.id).toBe('grp-main')
    expect(findGroupOfPane(tree, 'sessions')?.panes).toEqual(['sessions'])
  })

  it('falls back to a group hosting the same placement when group ids differ', () => {
    disposers.push(
      registry.register({ id: 'sessions', area: 'panes', title: 'Sessions', data: { placement: 'left' } }),
      registry.register({ id: 'workspace', area: 'panes', title: 'Workspace', data: { placement: 'main' } }),
      registry.register({ id: 'session-tile:s1', area: 'panes', title: 'S1', data: { placement: 'main' } })
    )

    $tabStripDefault.set('auto')
    $layoutTree.set(
      split('row', [
        group(['sessions'], { id: 'custom-left', active: 'sessions' }),
        group(['session-tile:s1'], { id: 'custom-center', active: 'session-tile:s1' })
      ])
    )

    const defaultTree = split('row', [
      group(['sessions'], { id: 'grp-sessions', active: 'sessions' }),
      group(['workspace'], { id: 'grp-main', active: 'workspace' })
    ])

    declareDefaultTree(defaultTree)

    const tree = $layoutTree.get()!
    expect(findGroupOfPane(tree, 'workspace')?.id).toBe('custom-center')
    expect(findGroupOfPane(tree, 'sessions')?.panes).toEqual(['sessions'])
  })
})
