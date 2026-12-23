/** Every run across the fleet, newest first, filterable by what it was. */
import { useMemo, type CSSProperties } from 'react'
import { useSearchParams } from 'react-router-dom'

import { useRuns } from '@/api/console'
import type { PipelineSummary } from '@/api/types'
import { RunRow } from '@/components/run'
import { Button, PageBody, PageHeader, Segmented, Skeleton } from '@/components/ui'
import { cn } from '@/lib/format'
import { useNow } from '@/lib/useNow'
import { LaneBadge } from '@/pages/Now'

const FILTERS: { value: string; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'deploys', label: 'Deploys' },
  { value: 'push', label: 'Push CI' },
  { value: 'pr', label: 'PR checks' },
  { value: 'manual', label: 'Manual & watcher' },
  { value: 'failed', label: 'Failed' },
]

function dayLabel(iso: string | null | undefined, now: number): string {
  if (!iso) return 'Unknown'
  const d = new Date(iso)
  const today = new Date(now)
  const y = new Date(now - 86_400_000)
  if (d.toDateString() === today.toDateString()) return 'Today'
  if (d.toDateString() === y.toDateString()) return 'Yesterday'
  return d.toLocaleDateString([], { weekday: 'long', month: 'short', day: 'numeric' })
}

export function RunsPage({ repoId, embedded = false }: { repoId?: number; embedded?: boolean }) {
  const [sp, setSp] = useSearchParams()
  const filter = sp.get('show') ?? 'all'
  const limit = Number(sp.get('n')) || 60
  const kind = ['deploys', 'push', 'pr', 'manual'].includes(filter) ? filter : null
  const status = filter === 'failed' ? 'failed' : null
  const q = useRuns({ repoId, kind, status, days: 30, limit })
  const now = useNow(1000)
  const runs = useMemo(() => q.data?.runs ?? [], [q.data])
  const hour = Math.floor(now / 3_600_000)
  const scale = useMemo(() => {
    const xs = runs.map((r) => (r.queue_s ?? 0) + (r.duration_s ?? 0)).sort((a, b) => a - b)
    return xs.length ? xs[Math.floor(xs.length * 0.9)] || xs[xs.length - 1] : 0
  }, [runs])
  const groups = useMemo(() => {
    const out: { day: string; runs: PipelineSummary[] }[] = []
    for (const r of runs) {
      const day = dayLabel(r.created, now)
      if (!out.length || out[out.length - 1].day !== day) out.push({ day, runs: [] })
      out[out.length - 1].runs.push(r)
    }
    return out
    // `now` only matters across midnight
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runs, hour])

  const set = (patch: Record<string, string | null>) => {
    const next = new URLSearchParams(sp)
    for (const [k, v] of Object.entries(patch)) {
      if (v == null || v === 'all') next.delete(k)
      else next.set(k, v)
    }
    setSp(next, { replace: true })
  }
  const counts = q.data?.counts ?? {}

  const body = (
    <div className={cn('min-w-0 space-y-4', !embedded && 'page-in')}>
      <div className="flex min-w-0 flex-wrap items-center gap-3">
        <Segmented
          label="Show"
          value={filter}
          onChange={(v) => set({ show: v, n: null })}
          options={FILTERS.map((f) => ({
            value: f.value,
            label: (
              <span className="inline-flex items-center gap-1.5">
                {f.label}
                {counts[f.value] != null && <span className="tabular text-[11px] text-subtle">{counts[f.value]}</span>}
              </span>
            ),
          }))}
          className="max-w-full flex-wrap"
        />
        <span className="flex-1" />
        <span className="hidden items-center gap-3 text-[11.5px] text-muted md:inline-flex">
          <span className="inline-flex items-center gap-1.5">
            <span className="hatch h-1.5 w-3 rounded-full bg-track" aria-hidden />
            queue
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-1.5 w-3 rounded-full bg-bar" aria-hidden />
            CI
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-1.5 w-3 rounded-full bg-shipped" aria-hidden />
            deployed
          </span>
        </span>
      </div>

      {!q.data ? (
        <div className="space-y-2">
          {Array.from({ length: 8 }, (_, i) => (
            <Skeleton key={i} className="h-12 rounded-[8px]" />
          ))}
        </div>
      ) : !runs.length ? (
        <div className="rounded-[10px] border border-dashed border-border-strong px-4 py-8 text-center text-[13px] text-muted">
          No runs match this filter in the last 30 days.
        </div>
      ) : (
        <div className="space-y-5">
          {groups.map((g) => (
            <section key={g.day} className="min-w-0">
              <h3 className="kicker mb-1.5 px-1">{g.day}</h3>
              <div className="overflow-hidden rounded-[10px] border border-border bg-surface shadow-card">
                {g.runs.map((r, i) => (
                  <RunRow
                    key={`${r.repo_id}-${r.number}`}
                    run={r}
                    now={now}
                    scale={scale}
                    showRepo={!repoId}
                    className={cn(i > 0 && 'border-t border-border', i < 12 && 'rise-in')}
                    style={{ '--i': i } as CSSProperties}
                  />
                ))}
              </div>
            </section>
          ))}
          {q.data.next_offset != null && (
            <div className="flex justify-center">
              <Button onClick={() => set({ n: String(limit + 60) })} disabled={q.isFetching}>
                {q.isFetching ? 'Loading…' : 'Show more'}
              </Button>
            </div>
          )}
        </div>
      )}
      {q.data?.problems.map((p) => (
        <p key={p} className="text-[12px] text-warn-ink">
          {p}
        </p>
      ))}
    </div>
  )
  if (embedded) return body
  return (
    <>
      <PageHeader title="Runs" subtitle="Every pipeline across the fleet, newest first" actions={<LaneBadge />} />
      <PageBody>{body}</PageBody>
    </>
  )
}
