import { describe, expect, it } from 'vitest'

import type { BacktestIncident, OutageSample } from '@/api/types'
import { backtestBars, minutes, segments } from '@/lib/outage'

const T = Date.parse('2026-10-06T12:00:00Z')
const s = (min: number, bad: boolean): OutageSample => ({
  at: new Date(T + min * 60_000).toISOString(),
  bad,
  tripped: false,
  effective: false,
  mode: 'auto',
  states: {},
})

describe('segments', () => {
  it('run-length encodes consecutive equal states', () => {
    const samples = [s(0, false), s(1, false), s(2, true), s(3, true), s(4, false)]
    const segs = segments(samples, (x) => (x.bad ? 'bad' : 'ok'), T, T + 5 * 60_000)
    expect(segs.map((g) => g.state)).toEqual(['ok', 'bad', 'ok'])
    expect(segs[1]).toEqual({ start: T + 2 * 60_000, end: T + 4 * 60_000, state: 'bad' })
  })

  it('marks silences longer than 3 min as gaps, never as healthy', () => {
    const samples = [s(0, false), s(10, false)]
    const segs = segments(samples, () => 'ok', T, T + 11 * 60_000)
    expect(segs.map((g) => g.state)).toEqual(['ok', 'gap', 'ok'])
  })

  it('shows a leading gap when the window starts before the first sample', () => {
    const segs = segments([s(30, false)], () => 'ok', T, T + 31 * 60_000)
    expect(segs[0].state).toBe('gap')
  })
})

describe('backtestBars', () => {
  it('places impact and failsafe-on inside the padded window', () => {
    const inc = {
      created_at: '2026-10-05T19:11:00Z',
      resolved_at: '2026-10-05T22:49:00Z',
      component_impact: ['2026-10-05T19:11:00Z', '2026-10-05T21:54:00Z'],
      trip_at: '2026-10-05T19:14:00Z',
      clear_at: '2026-10-05T23:05:00Z',
    } as BacktestIncident
    const b = backtestBars(inc)
    expect(b.on).not.toBeNull()
    expect(b.impact.left).toBeLessThan(b.on!.left)
    expect(b.on!.right).toBeGreaterThan(b.impact.right)
    expect(b.on!.right).toBeLessThanOrEqual(100)
  })
})

describe('minutes', () => {
  it('formats short and long spans', () => {
    expect(minutes(2.2)).toBe('2.2 min')
    expect(minutes(15)).toBe('15 min')
    expect(minutes(558)).toBe('9 h 18 min')
    expect(minutes(null)).toBe('-')
  })
})
