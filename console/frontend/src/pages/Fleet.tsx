import { Link } from 'react-router-dom'

import { useFleet, type FleetRepo } from '@/api/analytics'
import { HistoryNote, Kpi, KpiRow, NotConfigured, P50P95, RangeControl } from '@/components/analytics'
import { Sparkbars } from '@/components/charts'
import { StatusIcon } from '@/components/status'
import { PageBody, PageHeader, Panel, Skeleton, Time } from '@/components/ui'
import { cn } from '@/lib/format'
import { dur, rate, useRange } from '@/lib/range'
import { useNow } from '@/lib/useNow'

const RANGE = [
  { value: 7, label: '7 days' },
  { value: 30, label: '30 days' },
]

const TH = 'px-2.5 py-2 text-left text-[12px] font-normal text-muted align-bottom'

function successTone(v?: number | null): string {
  if (v == null) return 'text-subtle'
  if (v < 0.8) return 'text-fail-ink'
  if (v < 0.95) return 'text-warn-ink'
  return 'text-fg'
}

function LastRun({ r, now }: { r: FleetRepo; now: number }) {
  if (!r.last) return <span className="text-subtle">No runs yet</span>
  return (
    <span className="inline-flex min-w-0 items-center gap-1 text-subtle">
      <span className="tabular">#{r.last.number}</span>
      <span aria-hidden>·</span>
      <Time iso={r.last.created} now={now} />
      {r.last.event && (
        <>
          <span aria-hidden>·</span>
          <span className="truncate">{r.last.event.replace('_', ' ')}</span>
        </>
      )}
    </span>
  )
}

function CacheSplit({ r }: { r: FleetRepo }) {
  const parts = [
    r.ci_cold.n ? `${r.ci_cold.n} cold` : null,
    r.ci_warm.n ? `${r.ci_warm.n} warm` : null,
    r.ci_cached.n ? `${r.ci_cached.n} cached` : null,
  ].filter(Boolean)
  if (!parts.length) return <span className="text-subtle">-</span>
  return (
    <div className="min-w-0">
      <div className="tabular whitespace-nowrap">
        <span className="text-muted">cold </span>
        <span className={r.ci_cold.n ? 'text-fg' : 'text-subtle'}>{dur(r.ci_cold.p50)}</span>
        <span className="text-muted"> · warm </span>
        <span className={r.ci_warm.n ? 'text-fg' : 'text-subtle'}>{dur(r.ci_warm.p50)}</span>
      </div>
      <div className="truncate text-[12px] text-subtle">{parts.join(' · ')}</div>
    </div>
  )
}

function Deploys({ r }: { r: FleetRepo }) {
  if (!r.failsafe_deploys) {
    return (
      <div>
        <span className="text-subtle">none</span>
        {r.failsafe_deploys_30d > 0 && <div className="text-[12px] text-subtle">{r.failsafe_deploys_30d} in 30d</div>}
      </div>
    )
  }
  return (
    <div className="min-w-0">
      <P50P95 p50={r.deploy.p50} p95={r.deploy.n > 1 ? r.deploy.p95 : null} />
      <div className="text-[12px] text-subtle">
        {r.failsafe_deploys} deploy{r.failsafe_deploys === 1 ? '' : 's'}
      </div>
    </div>
  )
}

function RepoName({ r, now }: { r: FleetRepo; now: number }) {
  return (
    <div className="min-w-0">
      <div className="flex min-w-0 items-center gap-2">
        {r.last ? <StatusIcon status={r.last.status} className="h-3.5 w-3.5" /> : <span className="h-3.5 w-3.5 shrink-0" />}
        <Link to={`/pipelines/${r.repo_id}`} className="truncate font-medium text-fg hover:underline" title={r.repo}>
          {r.name}
        </Link>
      </div>
      <div className="mt-0.5 truncate pl-[22px] text-[12px]">
        <LastRun r={r} now={now} />
      </div>
    </div>
  )
}

function FleetTable({ repos, days, now }: { repos: FleetRepo[]; days: number; now: number }) {
  return (
    <table className="hidden w-full table-fixed text-[13px] xl:table">
      <thead>
        <tr className="border-b border-border">
          <th className={cn(TH, 'pl-4')}>Repository</th>
          <th className={cn(TH, 'w-[132px]')}>Runs · {days}d</th>
          <th className={cn(TH, 'w-[84px] text-right')} title="success / (success + failure + error + killed)">
            Success
          </th>
          <th className={cn(TH, 'w-[112px] text-right')} title="CI workflows, successful runs: p50 · p95">
            CI p50 · p95
          </th>
          <th className={cn(TH, 'w-[188px]')} title="CI p50 by Dagger dependency cache: cold = dependency image missed">
            Cold vs warm CI
          </th>
          <th className={cn(TH, 'w-[124px] text-right')} title="Only runs where Roadrunner really deployed">
            Roadrunner deploy
          </th>
          <th className={cn(TH, 'w-[96px] pr-4 text-right')} title="Pipeline created → first workflow started: p50 · p95">
            Queue wait
          </th>
        </tr>
      </thead>
      <tbody>
        {repos.map((r) => (
          <tr key={r.repo_id} className="border-b border-row align-top last:border-0">
            <td className="py-2.5 pr-2.5 pl-4">
              <RepoName r={r} now={now} />
            </td>
            <td className="px-2.5 py-2.5">
              <Sparkbars days={r.daily} />
              <div className="tabular mt-0.5 text-[12px] text-subtle">
                {r.runs} run{r.runs === 1 ? '' : 's'}
                {r.daily.some((d) => d.failed) ? ` · ${r.daily.reduce((a, d) => a + d.failed, 0)} failed` : ''}
              </div>
            </td>
            <td className="tabular px-2.5 py-2.5 text-right">
              <div className={successTone(r.success_rate)}>{rate(r.success_rate)}</div>
              <div className="text-[12px] text-subtle">
                {days === 7 ? `30d ${rate(r.success_rate_30d)}` : `7d ${rate(r.success_rate_7d)}`}
              </div>
            </td>
            <td className="tabular px-2.5 py-2.5 text-right">
              <div className="text-fg">{dur(r.ci.p50)}</div>
              <div className="text-[12px] text-subtle">{r.ci.n > 1 ? `p95 ${dur(r.ci.p95)}` : r.ci.n ? '1 run' : ''}</div>
            </td>
            <td className="px-2.5 py-2.5">
              <CacheSplit r={r} />
            </td>
            <td className="tabular px-2.5 py-2.5 text-right">
              <Deploys r={r} />
            </td>
            <td className="tabular py-2.5 pr-4 pl-2.5 text-right">
              <div className="text-fg">{dur(r.queue.p50)}</div>
              <div className="text-[12px] text-subtle">{r.queue.n > 1 ? `p95 ${dur(r.queue.p95)}` : ''}</div>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function Cell({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="text-[12px] text-muted">{label}</dt>
      <dd className="tabular mt-0.5 min-w-0 text-[13px]">{children}</dd>
    </div>
  )
}

function FleetCards({ repos, days, now }: { repos: FleetRepo[]; days: number; now: number }) {
  return (
    <ul className="grid grid-cols-1 gap-px bg-border md:grid-cols-2 xl:hidden">
      {repos.map((r) => (
        <li key={r.repo_id} className="min-w-0 bg-surface px-4 py-3.5">
          <RepoName r={r} now={now} />
          <div className="mt-3">
            <Sparkbars days={r.daily} />
          </div>
          <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-3 sm:grid-cols-3">
            <Cell label={`Success · ${days}d`}>
              <span className={successTone(r.success_rate)}>{rate(r.success_rate)}</span>
              <span className="text-subtle"> of {r.finished}</span>
            </Cell>
            <Cell label="CI p50 · p95">
              <P50P95 p50={r.ci.p50} p95={r.ci.n > 1 ? r.ci.p95 : null} />
            </Cell>
            <Cell label="Queue wait">
              <P50P95 p50={r.queue.p50} p95={r.queue.n > 1 ? r.queue.p95 : null} />
            </Cell>
            <Cell label="Cold vs warm CI">
              <CacheSplit r={r} />
            </Cell>
            <Cell label="Roadrunner deploy">
              <Deploys r={r} />
            </Cell>
          </dl>
        </li>
      ))}
    </ul>
  )
}

export function FleetPage() {
  const [days, setDays] = useRange('days', [7, 30], 7)
  const { data, isLoading, isFetching } = useFleet(days)
  const now = useNow(30_000)
  const t = data?.totals
  const active = data?.repos.filter((r) => r.runs > 0).length ?? 0
  const ranCold = t ? t.cold + t.warm : 0
  return (
    <>
      <PageHeader
        title="Fleet"
        subtitle="Every repo on Roadrunner"
        actions={<RangeControl value={days} onChange={setDays} options={RANGE} />}
      />
      <PageBody className={cn('space-y-5 transition-opacity', isFetching && !isLoading && 'opacity-70')}>
        {isLoading || !data ? (
          <>
            <Skeleton className="h-[92px] w-full" />
            <Skeleton className="h-[420px] w-full" />
          </>
        ) : !data.configured ? (
          <Panel>
            <NotConfigured problems={data.problems} />
          </Panel>
        ) : (
          <>
            <KpiRow>
              <Kpi label={`Pipelines · ${days}d`} value={t!.runs} hint={`${active} of ${data.repos.length} repos ran`} />
              <Kpi
                label="Success rate"
                value={rate(t!.success_rate)}
                tone={successTone(t!.success_rate)}
                hint={`${t!.finished} finished`}
              />
              <Kpi label="CI p50" value={dur(t!.ci.p50)} hint={`p95 ${dur(t!.ci.p95)} · ${t!.ci.n} green runs`} />
              <Kpi label="Queue wait p50" value={dur(t!.queue.p50)} hint={`p95 ${dur(t!.queue.p95)}`} />
              <Kpi
                label="Cold CI runs"
                value={ranCold ? `${t!.cold} of ${ranCold}` : '-'}
                hint={`dependency image missed · ${t!.cached} fully cached`}
              />
              <Kpi
                label="Roadrunner deploys"
                value={t!.failsafe_deploys}
                hint="the lane really deployed (interlock: deployed)"
              />
            </KpiRow>

            <Panel
              title="Repositories"
              aside={<span>Most recently active first</span>}
            >
              <FleetTable repos={data.repos} days={days} now={now} />
              <FleetCards repos={data.repos} days={days} now={now} />
            </Panel>

            <HistoryNote since={data.collecting_since}>
              Pipelines are read from Woodpecker with a 30-day backfill. CI durations are successful runs only; cold
              means the dependency image missed and was rebuilt, cached means every Dagger call came from cache. Deploy
              durations count only runs where Roadrunner deployed, the switch-off no-op is excluded.
            </HistoryNote>
          </>
        )}
      </PageBody>
    </>
  )
}
