import { cleanup, render } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import type { HermesBranchPullRequest } from '@/global'

import { prStyle, PrTag } from './pr-tag'

const pr = (over: Partial<HermesBranchPullRequest> = {}): HermesBranchPullRequest => ({
  branch: 'feat/x',
  draft: false,
  number: 7,
  state: 'open',
  title: 'Add x',
  url: 'https://github.com/o/r/pull/7',
  ...over
})

describe('PrTag CI colour', () => {
  afterEach(cleanup)

  it('turns an open PR red when its head commit has a failing check', () => {
    expect(prStyle(pr({ ci: 'failing' })).className).toBe('text-(--ui-red)')
    expect(prStyle(pr({ ci: 'failing' })).icon).toBe('git-pull-request')
  })

  it('keeps open PRs green when CI is passing, pending or unknown', () => {
    for (const ci of ['passing', 'pending', undefined] as const) {
      expect(prStyle(pr({ ci })).className).toBe('text-(--ui-green)')
    }
  })

  it('does not paint merged, closed or draft PRs by CI', () => {
    expect(prStyle(pr({ ci: 'failing', state: 'merged' })).className).toBe('text-(--ui-purple)')
    expect(prStyle(pr({ ci: 'failing', draft: true })).className).toBe('text-(--ui-text-quaternary)')
  })

  it('marks the rendered chip so the failure is queryable', () => {
    const { container } = render(<PrTag pr={pr({ ci: 'failing' })} />)
    const button = container.querySelector('button[data-pr-link]')!

    expect(button.getAttribute('data-pr-ci')).toBe('failing')
    expect(button.className).toContain('text-(--ui-red)')
  })
})
