/** Formatting for the lane vs GitHub Actions page (unit-tested). */

/** Ratios within this band of 1.0 read as "about even" (backend EVEN_BAND). */
export const EVEN_BAND = 0.05

export type Side = 'faster' | 'slower' | 'even' | 'unknown'

/** ratio = GitHub Actions time / lane time: > 1 means the lane is faster. */
export function side(ratio: number | null | undefined): Side {
  if (ratio == null || !(ratio > 0)) return 'unknown'
  if (Math.abs(ratio - 1) < EVEN_BAND) return 'even'
  return ratio > 1 ? 'faster' : 'slower'
}

export function factor(ratio: number): number {
  return ratio >= 1 ? ratio : 1 / ratio
}

function fmtFactor(k: number): string {
  return k >= 10 ? `${Math.round(k)}` : k.toFixed(1)
}

/** 2.34 → "2.3× faster"; 0.5 → "2.0× slower"; 1.02 → "about even". */
export function speedLabel(ratio: number | null | undefined): string {
  const s = side(ratio)
  if (s === 'unknown') return '-'
  if (s === 'even') return 'about even'
  return `${fmtFactor(factor(ratio as number))}× ${s}`
}

/** Bar geometry for a diverging, log-scaled ratio bar centred on 1×:
 * `pct` is the share of one half (0–100) the bar fills, capped at `cap`×. */
export function ratioBar(ratio: number | null | undefined, cap = 8): { side: Side; pct: number } {
  const s = side(ratio)
  if (s === 'unknown') return { side: s, pct: 0 }
  const k = Math.min(factor(ratio as number), cap)
  return { side: s, pct: Math.max(2, (Math.log(k) / Math.log(cap)) * 100) }
}

/** Minutes per week, compact: 45 → "45 min", 820 → "13.7 h", 14880 → "248 h". */
export function minutes(min: number | null | undefined): string {
  if (min == null || Number.isNaN(min)) return '-'
  const m = Math.abs(min)
  if (m < 120) return `${Math.round(m)} min`
  const h = m / 60
  return `${h >= 100 ? Math.round(h).toLocaleString('en-US') : h.toFixed(1)} h`
}

export function usd(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return '-'
  return v >= 100 ? `$${Math.round(v).toLocaleString('en-US')}` : `$${v.toFixed(v >= 10 ? 0 : 2)}`
}

export function share(v: number | null | undefined): string {
  if (v == null) return '-'
  const p = v * 100
  return p > 0 && p < 1 ? '<1%' : `${Math.round(p)}%`
}
