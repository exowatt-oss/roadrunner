/** Pure scale / tick helpers for the hand-drawn SVG charts (unit-tested). */

export type Scale = (v: number) => number

export function linear(d0: number, d1: number, r0: number, r1: number): Scale {
  const span = d1 - d0 || 1
  return (v) => r0 + ((v - d0) / span) * (r1 - r0)
}

/** Log10 scale; values ≤ 0 clamp to the domain minimum. */
export function log(d0: number, d1: number, r0: number, r1: number): Scale {
  const a = Math.log10(Math.max(d0, 1e-3))
  const b = Math.log10(Math.max(d1, d0 * 1.0001, 1e-3))
  return (v) => r0 + ((Math.log10(Math.max(v, d0)) - a) / (b - a || 1)) * (r1 - r0)
}

const DURATION_STOPS = [1, 2, 5, 10, 20, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200]

/** A log domain in seconds that brackets the data on round stops. */
export function durationDomain(values: number[]): [number, number] {
  const xs = values.filter((v) => v != null && Number.isFinite(v) && v > 0)
  if (!xs.length) return [5, 600]
  const lo = Math.min(...xs)
  const hi = Math.max(...xs)
  const d0 = [...DURATION_STOPS].reverse().find((s) => s <= lo) ?? 1
  const d1 = DURATION_STOPS.find((s) => s >= hi) ?? Math.ceil(hi / 3600) * 3600
  return d1 > d0 ? [d0, d1] : [d0, d0 * 10]
}

/** Round tick positions for a log duration axis (at most ~`max` ticks). */
export function durationTicks(d0: number, d1: number, max = 7): number[] {
  const inside = DURATION_STOPS.filter((s) => s >= d0 && s <= d1)
  if (inside.length <= max) return inside
  const keep = [1, 10, 60, 300, 600, 1800, 3600].filter((s) => s >= d0 && s <= d1)
  return keep.length >= 2 ? keep : inside.filter((_, i) => i % 2 === 0)
}

/** "5s", "1m", "20m", "1h", axis labels (shorter than formatDuration). */
export function durationTick(s: number): string {
  if (s < 60) return `${s}s`
  if (s < 3600) return `${Math.round(s / 60)}m`
  return `${Math.round(s / 3600)}h`
}

/** 0 … max in at most `count` round steps, for counts / percentages. */
export function linearTicks(max: number, count = 4): number[] {
  if (!(max > 0)) return [0, 1]
  const raw = max / count
  const mag = 10 ** Math.floor(Math.log10(raw))
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => max / s <= count) ?? 10 * mag
  const ticks: number[] = []
  for (let t = 0; t <= max + step * 1e-9; t += step) ticks.push(Number(t.toFixed(10)))
  if (ticks[ticks.length - 1] < max) ticks.push(Number((ticks[ticks.length - 1] + step).toFixed(10)))
  return ticks
}

const HOUR = 3_600_000
const DAY = 24 * HOUR

/** Local-time ticks for a time axis spanning [t0, t1] ms. */
export function timeTicks(t0: number, t1: number, width: number): { t: number; label: string }[] {
  const span = t1 - t0
  if (!(span > 0)) return []
  const maxTicks = Math.max(2, Math.floor(width / 84))
  const steps = [HOUR, 2 * HOUR, 3 * HOUR, 6 * HOUR, 12 * HOUR, DAY, 2 * DAY, 5 * DAY, 7 * DAY]
  const step = steps.find((s) => span / s <= maxTicks) ?? 14 * DAY
  const start = new Date(t0)
  if (step >= DAY) start.setHours(0, 0, 0, 0)
  else start.setMinutes(0, 0, 0)
  const out: { t: number; label: string }[] = []
  for (let t = start.getTime(); t <= t1; t += step) {
    if (t < t0) continue
    const d = new Date(t)
    if (step >= DAY) {
      // Align multi-day steps to local midnights (DST-safe enough for labels).
      out.push({ t, label: d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) })
    } else if (d.getHours() === 0) {
      out.push({ t, label: d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) })
    } else {
      out.push({ t, label: d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' }) })
    }
  }
  return out
}

/** Index of the item whose `t` is closest to `x` (items sorted by t). */
export function nearestIndex(ts: number[], x: number): number {
  if (!ts.length) return -1
  let lo = 0
  let hi = ts.length - 1
  while (lo < hi) {
    const mid = (lo + hi) >> 1
    if (ts[mid] < x) lo = mid + 1
    else hi = mid
  }
  if (lo > 0 && Math.abs(ts[lo - 1] - x) <= Math.abs(ts[lo] - x)) return lo - 1
  return lo
}

export function percent(v: number | null | undefined, digits = 0): string {
  if (v == null || Number.isNaN(v)) return '-'
  return `${(v * 100).toFixed(digits)}%`
}

/** 171019407360 → "171 GB" (decimal units, like the disk tools report). */
export function formatBytes(b: number | null | undefined): string {
  if (b == null || Number.isNaN(b)) return '-'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let v = b
  let i = 0
  while (v >= 1000 && i < units.length - 1) {
    v /= 1000
    i++
  }
  return `${v >= 100 || i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`
}

/** Deterministic jitter in [-1, 1] for strip-plot dots (stable across renders). */
export function jitter(seed: number): number {
  const x = Math.sin(seed * 12.9898) * 43758.5453
  return (x - Math.floor(x)) * 2 - 1
}
