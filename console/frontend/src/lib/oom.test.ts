import { describe, expect, it } from 'vitest'

import type { EngineHost } from '@/api/engines'

import { oomBadge } from './oom'

const base: EngineHost = { key: 'engine-1', label: 'Engine 1', host: '198.51.100.8', metrics: true, reachable: true } as EngineHost
const now = Date.parse('2026-10-13T18:00:00Z')

describe('oomBadge', () => {
  it('counts the kernel OOM kills of the last 7 days when the VM exports them', () => {
    const b = oomBadge({ ...base, oom_kills: 0, vm_oom_kills_7d: 2, vm_oom_kills_24h: 1, last_oom_kill: now / 1000 - 3 * 3600 }, now)
    expect(b.count).toBe(2)
    expect(b.window).toBe('7d')
    expect(b.title).toBe(
      'Kernel OOM kills on this VM in the last 7 days (1 in 24 h; last 3h ago). OOM kills inside the engine container since it started: 0.',
    )
  })

  it('shows nothing once a week has passed, even if the engine counter is from a restart ago', () => {
    expect(oomBadge({ ...base, oom_kills: 0, vm_oom_kills_7d: 0, vm_oom_kills_24h: 0, last_oom_kill: null }, now).count).toBe(0)
  })

  it('falls back to the engine container counter on a VM without the window metrics', () => {
    const b = oomBadge({ ...base, oom_kills: 1 }, now)
    expect(b).toEqual({ count: 1, window: null, title: 'OOM kills inside the engine container since it started: 1.' })
  })
})
