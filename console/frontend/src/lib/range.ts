import { useSearchParams } from 'react-router-dom'

import { formatDuration } from '@/lib/format'

/** A number kept in the URL (`?days=7`) so links and reloads keep the slice.
 * `allowed = null` accepts any positive integer (e.g. a repo id). */
export function useRange(param: string, allowed: number[] | null, fallback: number): [number, (v: number) => void] {
  const [sp, setSp] = useSearchParams()
  const raw = Number(sp.get(param))
  const value = allowed ? (allowed.includes(raw) ? raw : fallback) : Number.isInteger(raw) && raw > 0 ? raw : fallback
  const set = (v: number) => {
    const next = new URLSearchParams(sp)
    if (v === fallback) next.delete(param)
    else next.set(param, String(v))
    setSp(next, { replace: true })
  }
  return [value, set]
}

export const DAY_OPTIONS = [
  { value: 1, label: '24h' },
  { value: 7, label: '7 days' },
  { value: 30, label: '30 days' },
]

export function dur(v?: number | null): string {
  return v == null ? '-' : formatDuration(v)
}

export function rate(v?: number | null): string {
  return v == null ? '-' : `${Math.round(v * 100)}%`
}
