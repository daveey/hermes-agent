import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type * as ApiClient from '@/api/client'
import { $apiRequestScope } from '@/api/client'
import { Butterbar } from '@/app/shell/butterbar'
import { EXPECTED_API_PROTOCOL_VERSION } from '@/lib/protocol-handshake'

import { VersionMismatchBanner } from './version-mismatch-banner'

const hermesApiMock = vi.fn()

vi.mock('@/api/client', async importOriginal => {
  const actual = await importOriginal<typeof ApiClient>()

  return {
    ...actual,
    hermesApi: (...args: unknown[]) => hermesApiMock(...args)
  }
})

describe('VersionMismatchBanner', () => {
  beforeEach(() => {
    hermesApiMock.mockReset()
    $apiRequestScope.set({ profile: null, connectionId: null })
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders nothing when Desktop and Hub protocol versions match', async () => {
    hermesApiMock.mockResolvedValueOnce({
      ok: true,
      api_protocol_version: EXPECTED_API_PROTOCOL_VERSION,
      git_branch: null
    })

    render(
      <>
        <Butterbar />
        <VersionMismatchBanner />
      </>
    )

    await waitFor(() => expect(hermesApiMock).toHaveBeenCalledTimes(1))
    expect(screen.queryByTestId('version-mismatch-banner')).toBeNull()
  })

  it('registers a dismissible warning in Butterbar when Hub protocol version mismatches', async () => {
    hermesApiMock.mockResolvedValueOnce({
      ok: true,
      api_protocol_version: 1,
      git_branch: 'realign/upstream-v2'
    })

    render(
      <>
        <Butterbar />
        <VersionMismatchBanner />
      </>
    )

    const banner = await screen.findByTestId('version-mismatch-banner')
    expect(banner.textContent).toContain('version mismatch — rebuild/sync before trusting status')
    expect(banner.textContent).toContain('realign/upstream-v2 (v1)')

    const closeBtn = screen.getByRole('button')
    fireEvent.click(closeBtn)

    await waitFor(() => expect(screen.queryByTestId('version-mismatch-banner')).toBeNull())
  })

  it('clears stale mismatch on connectionId switch and handles rejected health calls silently', async () => {
    hermesApiMock
      .mockResolvedValueOnce({
        ok: true,
        api_protocol_version: 1,
        git_branch: 'stale-branch'
      })
      .mockRejectedValueOnce(new Error('network unreachable'))

    render(
      <>
        <Butterbar />
        <VersionMismatchBanner />
      </>
    )

    await screen.findByTestId('version-mismatch-banner')

    act(() => {
      $apiRequestScope.set({ profile: null, connectionId: 'hub-b' })
    })

    await waitFor(() => expect(hermesApiMock).toHaveBeenCalledTimes(2))
    expect(screen.queryByTestId('version-mismatch-banner')).toBeNull()
  })
})
