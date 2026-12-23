import { Fragment, useMemo } from 'react'
import { ChevronDown } from 'lucide-react'

import { useTiming, type StepTiming, type TimingOut } from '@/api/analytics'
import { useRepos } from '@/api/hooks'
import { HistoryNote, Kpi, KpiRow, NotConfigured, RangeControl } from '@/components/analytics'
import { Legend, LegendItem, StripChart, TimeChart } from '@/components/charts'
import { Empty, PageBody, PageHeader, Panel, Skeleton } from '@/components/ui'
import { DOT_COLOR, SERIES, type DotKind } from '@/lib/chartColors'
import { cn, formatDuration } from '@/lib/format'
import { DAY_OPTIONS, dur, useRange } from '@/lib/range'
import { durationTick, percent } from '@/lib/scales'

const TH = 'px-3 py-2 text-left text-[12px] font-normal text-muted'

function RepoSelect({ value, onChange }: { value: number; onChange: (v: number) => void }) {
  const { data } = useRepos()
  const repos = useMemo(
    () => [...(data?.repos ?? [])].sort((a, b) => (a.name ?? a.full_name).localeCompare(b.name ?? b.full_name)),
    [data],
  )
  return (
    <label className="relative inline-flex items-center">
      <span className="sr-only">Repository</span>
      <select
        value={value}
        onChange={(e) => onChange(Number(e.target.value))}
        className="h-7 appearance-none rounded-md border border-border bg-surface pr-7 pl-2.5 text-[12px] font-medium text-fg-2 shadow-card transition-colors hover:border-border-strong focus-visible:outline-2"
      >
        <option value={0}>All repos</option>
        {repos.map((r) => (
          <option key={r.id} value={r.id}>
            {r.name ?? r.full_name}
          </option>
        ))}
      </select>
      <ChevronDown className="pointer-events-none absolute right-2 h-3.5 w-3.5 text-subtle" aria-hidden />
    </label>
  )
}

function dotKind(state?: string | null): DotKind {
  return state === 'cold' || state === 'warm' || state === 'cached' || state === 'ran' ? state : 'other'
}

function Distributions({ data }: { data: TimingOut }) {
  const rows = data.distributions
    .filter((d) => d.points.length)
    .map((d) => ({
      key: d.repo,
      label: d.name,
      sub: `${d.n} green run${d.n === 1 ? '' : 's'}`,
      p25: d.p25,
      p50: d.p50,
      p75: d.p75,
      p95: d.p95,
      points: d.points.map((p) => ({
        v: Math.max(p.v, 0.5),
        kind: dotKind(p.state),
        failed: p.status !== 'success',
        title: `${d.name} #${p.number} · ${formatDuration(p.v)}${p.state ? ` · ${p.state}` : ''}${p.status !== 'success' ? ` · ${p.status}` : ''}`,
      })),
    }))
  if (!rows.length) return <Empty>No finished CI runs in this range.</Empty>
  return (
    <div className="px-4 pt-3 pb-4">
      <StripChart
        rows={rows}
        caption="CI workflows, one dot per run · log scale"
        ariaLabel={`CI duration distribution for ${rows.length} repositories`}
      />
      <Legend className="mt-3">
        <LegendItem color={DOT_COLOR.cold} label="cold (dependency image rebuilt)" kind="dot" />
        <LegendItem color={DOT_COLOR.warm} label="warm" kind="dot" />
        <LegendItem color={DOT_COLOR.cached} label="cached (no work ran)" kind="dot" />
        <LegendItem color="var(--fail)" label="failed" kind="ring" />
        <span className="inline-flex items-center gap-1.5">
          <span className="inline-block h-3 w-[2px] rounded bg-fg" aria-hidden />
          p50
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="inline-block h-2.5 w-[1.5px] bg-muted" aria-hidden />
          p95
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="inline-block h-2 w-4 rounded-[2px] bg-track-strong" aria-hidden />
          middle half
        </span>
      </Legend>
    </div>
  )
}

function ConcurrencyPanel({ data }: { data: TimingOut }) {
  const c = data.concurrency
  const t0 = Date.parse(data.since)
  const t1 = Date.parse(data.until)
  const bucket = c.bucket_s >= 3600 ? `${c.bucket_s / 3600}h` : `${Math.round(c.bucket_s / 60)} min`
  return (
    <Panel
      title="Concurrency vs slots"
      aside={
        <span className="tabular">
          peak {c.peak} of {c.cap} · at cap {percent(c.at_cap_share, 1)} · busy {percent(c.busy_share)}
        </span>
      }
      bodyClassName="px-4 pt-3 pb-4"
    >
      <TimeChart
        caption={`Workflows running, max per ${bucket}`}
        ariaLabel={`Woodpecker workflows running over time; peak ${c.peak} of ${c.cap} slots`}
        t0={t0}
        t1={t1}
        yMax={Math.max(c.cap + 2, c.peak, c.waiting_peak)}
        refLine={{ value: c.cap, label: `${c.cap} slots` }}
        series={[
          {
            key: 'running',
            label: 'Running',
            color: SERIES.wp,
            kind: 'area',
            points: c.series.map((p) => ({ t: Date.parse(p.t), v: p.running_max })),
          },
          {
            key: 'waiting',
            label: 'Waiting for a slot',
            color: SERIES.brand,
            kind: 'step',
            points: c.series.map((p) => ({ t: Date.parse(p.t), v: p.waiting_max })),
          },
        ]}
      />
    </Panel>
  )
}

function QueuePanel({ data }: { data: TimingOut }) {
  const pts = data.queue.map((q) => ({ t: Date.parse(q.at), v: q.v })).sort((a, b) => a.t - b.t)
  const all = data.queue.map((q) => q.v).sort((a, b) => a - b)
  const p = (f: number) => (all.length ? all[Math.min(all.length - 1, Math.floor(f * (all.length - 1)))] : null)
  const p95 = p(0.95)
  return (
    <Panel
      title="Queue wait"
      aside={
        <span className="tabular">
          p50 {dur(p(0.5))} · p95 {dur(p95)} · max {dur(all[all.length - 1])}
        </span>
      }
      bodyClassName="px-4 pt-3 pb-4"
    >
      <TimeChart
        caption="Pipeline created → first workflow started, one dot per pipeline"
        ariaLabel={`Queue wait per pipeline; p95 ${dur(p95)}`}
        t0={Date.parse(data.since)}
        t1={Date.parse(data.until)}
        format={(v) => formatDuration(v)}
        tick={(v) => durationTick(v)}
        series={[{ key: 'queue', label: 'Queue wait', color: SERIES.bar, kind: 'dots', points: pts }]}
        emptyText="No pipelines in this range."
      />
    </Panel>
  )
}

function CachePanel({ data }: { data: TimingOut }) {
  const c = data.cache
  return (
    <Panel
      title="Dagger cache hits"
      aside={<span>cached ops ÷ all ops, CI traces in Tempo</span>}
    >
      {!c.ops ? (
        <Empty>No Dagger traces matched to CI runs in this range yet.</Empty>
      ) : (
        <div className="grid min-w-0 gap-5 px-4 py-4 md:grid-cols-[180px_minmax(0,1fr)]">
          <div>
            <div className="text-[12px] text-muted">All CI runs</div>
            <div className="mt-1 text-[28px] leading-8 font-semibold tracking-[-0.02em] text-fg">{percent(c.ratio)}</div>
            <div className="mt-1 text-[12px] text-subtle">
              {c.cached.toLocaleString()} of {c.ops.toLocaleString()} ops · {c.traces} traces
            </div>
          </div>
          <ul className="min-w-0 space-y-2" aria-label="Cache hit ratio per repository">
            {c.repos.map((r) => (
              <li key={r.repo} className="grid min-w-0 grid-cols-[minmax(0,9rem)_minmax(0,1fr)_3.5rem] items-center gap-3 text-[13px]">
                <span className="truncate text-fg" title={r.repo}>
                  {r.name}
                </span>
                <span className="h-2 min-w-0 overflow-hidden rounded-full bg-track" aria-hidden>
                  <span className="block h-full rounded-full bg-bar" style={{ width: `${(r.ratio ?? 0) * 100}%` }} />
                </span>
                <span className="tabular text-right text-fg-2" title={`${r.cached} of ${r.ops} ops · ${r.pipelines} runs`}>
                  {percent(r.ratio)}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </Panel>
  )
}

function StepsTable({ steps }: { steps: StepTiming[] }) {
  const byRepo = useMemo(() => {
    const m = new Map<string, StepTiming[]>()
    for (const s of steps) m.set(s.repo, [...(m.get(s.repo) ?? []), s])
    return [...m.entries()]
  }, [steps])
  if (!steps.length) return <Empty>No successful steps in this range.</Empty>
  return (
    <table className="w-full table-fixed text-[13px]">
      <thead>
        <tr className="border-b border-border">
          <th className={cn(TH, 'pl-4')}>Step</th>
          <th className={cn(TH, 'hidden w-[34%] md:table-cell')}>
            <span className="sr-only">Bar</span>
          </th>
          <th className={cn(TH, 'w-[52px] text-right')}>Runs</th>
          <th className={cn(TH, 'w-[72px] text-right')}>p50</th>
          <th className={cn(TH, 'w-[72px] text-right')}>p95</th>
          <th className={cn(TH, 'hidden w-[72px] pr-4 text-right sm:table-cell')}>Max</th>
        </tr>
      </thead>
      <tbody>
        {byRepo.map(([repo, rows]) => {
          const max = Math.max(...rows.map((r) => r.p95 ?? r.p50 ?? 0), 1)
          return (
            <Fragment key={repo}>
              <tr className="border-b border-row bg-surface-2">
                <td colSpan={6} className="py-1.5 pl-4 text-[12px] font-medium text-fg-2">
                  {rows[0].name}
                </td>
              </tr>
              {rows.map((s) => (
                <tr key={`${s.workflow}/${s.step}`} className="border-b border-row last:border-0">
                  <td className="min-w-0 py-2 pr-3 pl-4">
                    <span className="mono truncate text-[12.5px] text-fg">{s.step}</span>
                    <span className="ml-2 text-[12px] text-subtle">{s.workflow}</span>
                  </td>
                  <td className="hidden px-3 py-2 md:table-cell">
                    <div className="relative h-2 rounded-full bg-track" aria-hidden>
                      <div className="absolute inset-y-0 left-0 rounded-full bg-bar" style={{ width: `${((s.p50 ?? 0) / max) * 100}%` }} />
                      {s.p95 != null && (
                        <div className="absolute -top-0.5 h-3 w-[1.5px] bg-muted" style={{ left: `${(s.p95 / max) * 100}%` }} />
                      )}
                    </div>
                  </td>
                  <td className="tabular px-3 py-2 text-right text-muted">{s.n}</td>
                  <td className="tabular px-3 py-2 text-right text-fg">{dur(s.p50)}</td>
                  <td className="tabular px-3 py-2 text-right text-fg-2">{dur(s.p95)}</td>
                  <td className="tabular hidden py-2 pr-4 pl-3 text-right text-subtle sm:table-cell">{dur(s.max)}</td>
                </tr>
              ))}
            </Fragment>
          )
        })}
      </tbody>
    </table>
  )
}

export function TimingPage() {
  const [days, setDays] = useRange('days', [1, 7, 30], 7)
  const [repoParam, setRepoParam] = useRange('repo', null, 0)
  const { data, isLoading, isFetching } = useTiming(days, repoParam || null)
  const totals = useMemo(() => {
    if (!data) return null
    const pts = data.distributions.flatMap((d) => d.points)
    const green = pts.filter((p) => p.status === 'success')
    const s = green.map((p) => p.v).sort((a, b) => a - b)
    const q = (f: number) => (s.length ? s[Math.min(s.length - 1, Math.round(f * (s.length - 1)))] : null)
    return { runs: pts.length, green: green.length, p50: q(0.5), p95: q(0.95), cold: green.filter((p) => p.state === 'cold').length }
  }, [data])
  return (
    <>
      <PageHeader
        title="Timing"
        subtitle="Where the time goes on Roadrunner"
        actions={
          <>
            <RepoSelect value={repoParam} onChange={setRepoParam} />
            <RangeControl value={days} onChange={setDays} options={DAY_OPTIONS} />
          </>
        }
      />
      <PageBody className={cn('space-y-5 transition-opacity', isFetching && !isLoading && 'opacity-70')}>
        {isLoading || !data ? (
          <>
            <Skeleton className="h-[92px] w-full" />
            <Skeleton className="h-[360px] w-full" />
          </>
        ) : !data.configured ? (
          <Panel>
            <NotConfigured problems={data.problems} />
          </Panel>
        ) : (
          <>
            <KpiRow>
              <Kpi label="CI runs" value={totals!.runs} hint={`${totals!.green} green`} />
              <Kpi label="CI p50" value={dur(totals!.p50)} hint={`p95 ${dur(totals!.p95)}`} />
              <Kpi label="Cold runs" value={totals!.cold} hint="dependency image rebuilt" />
              <Kpi
                label="Peak concurrency"
                value={`${data.concurrency.peak} / ${data.concurrency.cap}`}
                hint={`at cap ${percent(data.concurrency.at_cap_share, 1)} of the time`}
              />
              <Kpi label="Dagger cache hits" value={percent(data.cache.ratio)} hint={`${data.cache.traces} traces`} />
            </KpiRow>

            <Panel title="CI duration per repo">
              <Distributions data={data} />
            </Panel>

            <div className="grid min-w-0 gap-5 xl:grid-cols-2">
              <ConcurrencyPanel data={data} />
              <QueuePanel data={data} />
            </div>

            <CachePanel data={data} />

            <Panel title="Step durations" aside={<span>successful steps · bar = p50, tick = p95</span>}>
              <StepsTable steps={data.steps} />
            </Panel>

            <HistoryNote since={data.collecting_since}>
              Concurrency counts Woodpecker workflows across every repo (each takes one agent slot); slots come from the
              server's live worker count.
            </HistoryNote>
          </>
        )}
      </PageBody>
    </>
  )
}
