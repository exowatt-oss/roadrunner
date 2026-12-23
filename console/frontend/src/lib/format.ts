/** Display helpers. All pure, all unit-tested. */

export function cn(...parts: (string | false | null | undefined)[]): string {
  return parts.filter(Boolean).join(' ')
}

/** 0.4 → "0.4s", 38.2 → "38s", 204 → "3m 24s", 3725 → "1h 2m". */
export function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null || Number.isNaN(seconds) || seconds < 0) return '-'
  if (seconds < 1) return seconds < 0.05 ? '<0.1s' : `${seconds.toFixed(1)}s`
  if (seconds < 10) return `${seconds.toFixed(1).replace(/\.0$/, '')}s`
  if (seconds < 60) return `${Math.round(seconds)}s`
  const s = Math.round(seconds)
  if (s < 3600) {
    const m = Math.floor(s / 60)
    const r = s % 60
    return r ? `${m}m ${r}s` : `${m}m`
  }
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  return m ? `${h}h ${m}m` : `${h}h`
}

export const formatMs = (ms: number | null | undefined) =>
  ms == null ? '-' : formatDuration(ms / 1000)

/** "just now", "42s ago", "5m ago", "3h ago", "2d ago", relative to `now`. */
export function formatRelative(iso: string | null | undefined, now: number = Date.now()): string {
  if (!iso) return '-'
  const t = Date.parse(iso)
  if (Number.isNaN(t)) return '-'
  const d = Math.round((now - t) / 1000)
  if (d < 5) return 'just now'
  if (d < 60) return `${d}s ago`
  if (d < 3600) return `${Math.floor(d / 60)}m ago`
  if (d < 86400) return `${Math.floor(d / 3600)}h ago`
  return `${Math.floor(d / 86400)}d ago`
}

export function formatAbsolute(iso: string | null | undefined): string {
  if (!iso) return ''
  const t = new Date(iso)
  if (Number.isNaN(t.getTime())) return ''
  return t.toLocaleString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

export function shortSha(sha: string | null | undefined): string {
  return sha ? sha.slice(0, 7) : '-'
}

/** Seconds elapsed since `iso` (for live-running durations). */
export function elapsedSince(iso: string | null | undefined, now: number = Date.now()): number | null {
  if (!iso) return null
  const t = Date.parse(iso)
  if (Number.isNaN(t)) return null
  return Math.max(0, (now - t) / 1000)
}

export function pct(n: number, d: number): string {
  if (!d) return '-'
  return `${Math.round((n / d) * 100)}%`
}

/** Nice tick step (1/2/5 × 10^k seconds, or minute multiples) for a time axis. */
export function niceTicks(totalMs: number, maxTicks = 6): number[] {
  if (!(totalMs > 0)) return [0]
  const steps = [
    100, 200, 500, 1_000, 2_000, 5_000, 10_000, 15_000, 30_000, 60_000, 120_000, 300_000, 600_000,
    900_000, 1_800_000, 3_600_000,
  ]
  const step = steps.find((s) => totalMs / s <= maxTicks) ?? Math.ceil(totalMs / maxTicks)
  const ticks: number[] = []
  for (let t = 0; t <= totalMs + 1e-6; t += step) ticks.push(t)
  return ticks
}

export function tickLabel(ms: number): string {
  if (ms === 0) return '0'
  if (ms < 1_000) return `${ms}ms`
  if (ms < 60_000) return `${ms / 1000}s`
  const m = Math.floor(ms / 60_000)
  const s = Math.round((ms % 60_000) / 1000)
  return s ? `${m}m${s}s` : `${m}m`
}

/** 0.946 → "95%", 1 → "100%", null → "-". */
export function formatPercent(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return '-'
  return `${Math.round(v * 100)}%`
}

/** ISO time shifted by `minutes` (null in → null out). */
export function addMinutes(iso: string | null | undefined, minutes: number): string | null {
  if (!iso) return null
  const t = Date.parse(iso)
  return Number.isNaN(t) ? null : new Date(t + minutes * 60_000).toISOString()
}
