import { describe, expect, it } from 'vitest'

import { formatDuration, formatRelative, niceTicks, pct, shortSha, tickLabel } from './format'

describe('formatDuration', () => {
  it.each([
    [null, '-'],
    [0.02, '<0.1s'],
    [0.4, '0.4s'],
    [2.0, '2s'],
    [38.2, '38s'],
    [60, '1m'],
    [204, '3m 24s'],
    [3725, '1h 2m'],
  ])('%s → %s', (input, out) => {
    expect(formatDuration(input as number | null)).toBe(out)
  })
})

describe('formatRelative', () => {
  const now = Date.parse('2026-10-05T12:00:00Z')
  it('buckets', () => {
    expect(formatRelative('2026-10-05T11:59:58Z', now)).toBe('just now')
    expect(formatRelative('2026-10-05T11:59:00Z', now)).toBe('1m ago')
    expect(formatRelative('2026-10-05T09:00:00Z', now)).toBe('3h ago')
    expect(formatRelative('2026-10-03T12:00:00Z', now)).toBe('2d ago')
    expect(formatRelative(null, now)).toBe('-')
  })
})

describe('axis ticks', () => {
  it('stays within ~6 ticks and starts at 0', () => {
    const t = niceTicks(212_600)
    expect(t[0]).toBe(0)
    expect(t.length).toBeLessThanOrEqual(7)
    expect(t).toEqual([0, 60_000, 120_000, 180_000])
    expect(tickLabel(90_000)).toBe('1m30s')
    expect(tickLabel(15_000)).toBe('15s')
  })
})

describe('misc', () => {
  it('pct and sha', () => {
    expect(pct(1, 4)).toBe('25%')
    expect(pct(1, 0)).toBe('-')
    expect(shortSha('85a82707b0072eab')).toBe('85a8270')
  })
})
