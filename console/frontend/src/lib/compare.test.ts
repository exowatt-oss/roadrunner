import { describe, expect, it } from 'vitest'

import { minutes, ratioBar, share, side, speedLabel, usd } from './compare'

describe('speedLabel', () => {
  it.each([
    [2.34, '2.3× faster'],
    [0.5, '2.0× slower'],
    [0.943, '1.1× slower'],
    [1.02, 'about even'],
    [0.96, 'about even'],
    [12.4, '12× faster'],
    [null, '-'],
    [0, '-'],
  ])('%s → %s', (ratio, out) => {
    expect(speedLabel(ratio)).toBe(out)
  })
})

describe('side', () => {
  it('reads the ratio as GitHub Actions time over lane time', () => {
    expect(side(3)).toBe('faster')
    expect(side(1 / 3)).toBe('slower')
    expect(side(1.049)).toBe('even')
    expect(side(undefined)).toBe('unknown')
  })
})

describe('ratioBar', () => {
  it('is symmetric on a log scale and capped', () => {
    const f = ratioBar(2)
    const s = ratioBar(0.5)
    expect(f.side).toBe('faster')
    expect(s.side).toBe('slower')
    expect(f.pct).toBeCloseTo(s.pct)
    expect(f.pct).toBeCloseTo(100 / 3) // log 2 / log 8
    expect(ratioBar(50).pct).toBe(100)
    expect(ratioBar(1.01)).toEqual({ side: 'even', pct: 2 })
    expect(ratioBar(null)).toEqual({ side: 'unknown', pct: 0 })
  })
})

describe('minutes / usd / share', () => {
  it('formats compactly', () => {
    expect(minutes(45.4)).toBe('45 min')
    expect(minutes(-821)).toBe('13.7 h')
    expect(minutes(14880)).toBe('248 h')
    expect(usd(89.28)).toBe('$89')
    expect(usd(4.5)).toBe('$4.50')
    expect(usd(1234.4)).toBe('$1,234')
    expect(share(0.7234)).toBe('72%')
    expect(share(0.004)).toBe('<1%')
  })
})
