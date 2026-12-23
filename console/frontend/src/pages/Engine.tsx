import { useEngine, type EngineOut } from '@/api/analytics'
import { HistoryNote, Kpi, KpiRow, NotConfigured, RangeControl } from '@/components/analytics'
import { Meter, TimeChart } from '@/components/charts'
import { StatusBadge } from '@/components/status'
import { PageBody, PageHeader, Panel, Skeleton, Time } from '@/components/ui'
import { SERIES } from '@/lib/chartColors'
import { cn, formatDuration } from '@/lib/format'
import { useRange } from '@/lib/range'
import { formatBytes } from '@/lib/scales'
import { useNow } from '@/lib/useNow'

const RANGE = [
  { value: 6, label: '6h' },
  { value: 24, label: '24h' },
  { value: 168, label: '7 days' },
]

const pctText = (v?: number | null) => (v == null ? '-' : `${Math.round(v)}%`)

function Health({ data, now }: { data: EngineOut; now: number }) {
  const l = data.latest
  const stale = l.at ? now - Date.parse(l.at) > 5 * 60_000 : true
  const mirrorsOk = l.mirror_age_s != null && l.mirror_age_s < 30 * 60
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-x-5 gap-y-2 rounded-[10px] border border-border bg-surface px-4 py-2.5 text-[13px] shadow-card">
      <span className="inline-flex items-center gap-2">
        <StatusBadge status={l.engine_active ? 'success' : 'failure'} label={l.engine_active ? 'Engine running' : 'Engine down'} subtle />
      </span>
      <span className="inline-flex items-center gap-2">
        <StatusBadge
          status={(l.agents_active ?? 0) >= 2 ? 'success' : 'failure'}
          label={`${l.agents_active ?? 0} of 2 agents`}
          subtle
        />
      </span>
      <span className="inline-flex items-center gap-2">
        <StatusBadge
          status={mirrorsOk ? 'success' : l.mirror_age_s == null ? 'unknown' : 'failure'}
          label={l.mirror_age_s == null ? 'Git mirrors: no data' : `Git mirrors synced ${formatDuration(l.mirror_age_s)} ago`}
          subtle
        />
      </span>
      {l.uptime_s != null && <span className="text-muted">up {formatDuration(l.uptime_s)}</span>}
      <span className={cn('ml-auto text-[12px]', stale ? 'text-warn-ink' : 'text-subtle')}>
        {l.at ? (
          <>
            sampled <Time iso={l.at} now={now} />
          </>
        ) : (
          'no sample yet'
        )}
      </span>
    </div>
  )
}

export function EnginePage() {
  const [hours, setHours] = useRange('hours', [6, 24, 168], 24)
  const { data, isLoading, isFetching } = useEngine(hours)
  const now = useNow(15_000)
  const l = data?.latest
  const t0 = data ? Date.parse(data.since) : 0
  const t1 = data ? Date.parse(data.until) : 0
  const memPct = l?.mem_total ? ((l.mem_used ?? 0) / l.mem_total) * 100 : null
  const diskPct = l?.disk_total ? ((l.disk_used ?? 0) / l.disk_total) * 100 : null
  const slots = data?.workers ?? 10
  return (
    <>
      <PageHeader
        title="Engine health"
        subtitle="Dagger engine and Woodpecker agents"
        actions={<RangeControl value={hours} onChange={setHours} options={RANGE} />}
      />
      <PageBody className={cn('space-y-5 transition-opacity', isFetching && !isLoading && 'opacity-70')}>
        {isLoading || !data || !l ? (
          <>
            <Skeleton className="h-11 w-full" />
            <Skeleton className="h-[92px] w-full" />
            <Skeleton className="h-[300px] w-full" />
          </>
        ) : !data.configured ? (
          <Panel>
            <NotConfigured problems={data.problems} />
          </Panel>
        ) : (
          <>
            {data.problems.length > 0 && (
              <p className="rounded-md border border-border bg-warn-soft px-3 py-2 text-[13px] text-warn-ink">
                {data.problems.join(' ')}
              </p>
            )}
            <Health data={data} now={now} />

            <KpiRow>
              <Kpi
                label="CPU"
                value={pctText(l.cpu_pct)}
                hint={`peak ${pctText(data.peaks.cpu_pct)} · ${l.ncpu ?? '?'} vCPU${l.iowait_pct != null && l.iowait_pct >= 1 ? ` · iowait ${pctText(l.iowait_pct)}` : ''}`}
              />
              <Kpi
                label="Memory"
                value={pctText(memPct)}
                hint={
                  <>
                    {formatBytes(l.mem_used)} of {formatBytes(l.mem_total)}
                    {memPct != null && <Meter className="mt-1.5" value={l.mem_used ?? 0} max={l.mem_total ?? 1} label="Memory used" />}
                  </>
                }
              />
              <Kpi
                label="Disk"
                value={pctText(diskPct)}
                hint={
                  <>
                    {formatBytes(l.disk_used)} of {formatBytes(l.disk_total)}
                    {l.cache_bytes != null && ` · cache ${formatBytes(l.cache_bytes)}`}
                    {diskPct != null && <Meter className="mt-1.5" value={l.disk_used ?? 0} max={l.disk_total ?? 1} label="Disk used" />}
                  </>
                }
              />
              <Kpi
                label="Load (1 min)"
                value={l.load1 != null ? l.load1.toFixed(1) : '-'}
                hint={l.ncpu && l.load1 != null ? `${(l.load1 / l.ncpu).toFixed(2)} per vCPU · peak ${data.peaks.load1?.toFixed(1) ?? '-'}` : undefined}
              />
              <Kpi
                label="Workflows running"
                value={l.wp_running != null ? `${l.wp_running} / ${slots}` : '-'}
                hint={`${l.wp_pending ?? 0} waiting · peak ${data.peaks.wp_running ?? '-'}`}
              />
            </KpiRow>

            <div className="grid min-w-0 gap-5 xl:grid-cols-2">
              <Panel title="CPU and memory" bodyClassName="px-4 pt-3 pb-4">
                <TimeChart
                  caption={data.bucket_s > 60 ? `CPU mean, memory max per ${Math.round(data.bucket_s / 60)} min` : 'Per minute'}
                  ariaLabel={`Engine VM CPU and memory; CPU peak ${pctText(data.peaks.cpu_pct)}, memory peak ${pctText(data.peaks.mem_pct)}`}
                  t0={t0}
                  t1={t1}
                  yMax={100}
                  format={(v) => `${Math.round(v)}%`}
                  tick={(v) => `${v}%`}
                  series={[
                    { key: 'cpu', label: 'CPU', color: SERIES.wp, kind: 'line', points: data.series.map((p) => ({ t: Date.parse(p.t), v: p.cpu_pct ?? null })) },
                    { key: 'mem', label: 'Memory', color: SERIES.strong, kind: 'line', points: data.series.map((p) => ({ t: Date.parse(p.t), v: p.mem_pct ?? null })) },
                  ]}
                />
              </Panel>
              <Panel title="Woodpecker workflows" bodyClassName="px-4 pt-3 pb-4">
                <TimeChart
                  caption="Running and waiting for an agent slot"
                  ariaLabel={`Woodpecker workflows running against ${slots} slots`}
                  t0={t0}
                  t1={t1}
                  yMax={Math.max(slots + 2, data.peaks.wp_running ?? 0, data.peaks.wp_pending ?? 0)}
                  refLine={{ value: slots, label: `${slots} slots` }}
                  series={[
                    { key: 'run', label: 'Running', color: SERIES.wp, kind: 'area', points: data.series.map((p) => ({ t: Date.parse(p.t), v: p.wp_running ?? null })) },
                    { key: 'wait', label: 'Waiting', color: SERIES.brand, kind: 'step', points: data.series.map((p) => ({ t: Date.parse(p.t), v: p.wp_pending ?? null })) },
                  ]}
                />
              </Panel>
            </div>

            <div className="grid min-w-0 gap-5 xl:grid-cols-2">
              <Panel title="Disk used" bodyClassName="px-4 pt-3 pb-4">
                <TimeChart
                  caption="Root filesystem, holds the Dagger engine cache, images and git mirrors"
                  ariaLabel={`Engine VM disk used; now ${formatBytes(l.disk_used)} of ${formatBytes(l.disk_total)}`}
                  t0={t0}
                  t1={t1}
                  yMax={l.disk_total ? Math.ceil(l.disk_total / 1e9 / 50) * 50 : undefined}
                  format={(v) => `${Math.round(v)} GB`}
                  tick={(v) => `${v}`}
                  refLine={l.disk_total ? { value: l.disk_total / 1e9, label: `${Math.round(l.disk_total / 1e9)} GB disk` } : undefined}
                  series={[
                    {
                      key: 'disk',
                      label: 'Disk used',
                      color: SERIES.strong,
                      kind: 'line',
                      points: data.series.map((p) => ({ t: Date.parse(p.t), v: p.disk_used != null ? p.disk_used / 1e9 : null })),
                    },
                  ]}
                />
              </Panel>
              <Panel title="Load" bodyClassName="px-4 pt-3 pb-4">
                <TimeChart
                  caption={`1-minute load average · ${l.ncpu ?? '?'} vCPU`}
                  ariaLabel={`Engine VM load average; peak ${data.peaks.load1?.toFixed(1) ?? '-'}`}
                  t0={t0}
                  t1={t1}
                  format={(v) => v.toFixed(1)}
                  refLine={l.ncpu ? { value: l.ncpu, label: `${l.ncpu} vCPU` } : undefined}
                  series={[
                    { key: 'load', label: 'Load', color: SERIES.strong, kind: 'line', points: data.series.map((p) => ({ t: Date.parse(p.t), v: p.load1 ?? null })) },
                  ]}
                />
              </Panel>
            </div>

            <HistoryNote since={data.collecting_since}>
              Read from node-exporter on the engine VM{data.source ? ` (${data.source.replace(/^https?:\/\//, '')})` : ''} and
              Woodpecker's queue. The engine's own cache size isn't exported yet, so the disk line stands in for it.
            </HistoryNote>
          </>
        )}
      </PageBody>
    </>
  )
}
