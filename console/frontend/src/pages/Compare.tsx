import type { ReactNode } from 'react'

import { useCompare, type CompareOut, type CompareRepo, type CompareWindow, type Dist } from '@/api/compare'
import { HistoryNote, Kpi, KpiRow, NotConfigured, RangeControl } from '@/components/analytics'
import { PageBody, PageHeader, Panel, Skeleton, Time } from '@/components/ui'
import { minutes, ratioBar, share, side, speedLabel, usd, type Side } from '@/lib/compare'
import { cn } from '@/lib/format'
import { dur, rate, useRange } from '@/lib/range'
import { useNow } from '@/lib/useNow'

const RANGE = [
  { value: 7, label: '7 days' },
  { value: 30, label: '30 days' },
]

const INK: Record<Side, string> = {
  faster: 'text-ok-ink',
  slower: 'text-warn-ink',
  even: 'text-fg',
  unknown: 'text-subtle',
}

const TH = 'px-2.5 py-2 text-left text-[12px] font-normal text-muted'

function Speed({ ratio, className }: { ratio?: number | null; className?: string }) {
  return <span className={cn('tabular whitespace-nowrap', INK[side(ratio)], className)}>{speedLabel(ratio)}</span>
}

/** Diverging bar on a log scale: right of centre = lane faster, left = slower; 8× fills a half. */
function RatioBar({ ratio, muted = false }: { ratio?: number | null; muted?: boolean }) {
  const b = ratioBar(ratio)
  return (
    <div className="relative h-1.5 w-full rounded-full bg-track" aria-hidden>
      <span className="absolute inset-y-[-3px] left-1/2 w-px bg-border-strong" />
      {b.side !== 'unknown' && (
        <span
          className={cn(
            'absolute inset-y-0 rounded-full',
            b.side === 'faster' ? 'left-1/2 bg-ok' : b.side === 'slower' ? 'right-1/2 bg-warn' : 'left-[49%] bg-bar',
            muted && 'opacity-40',
          )}
          style={{ width: `${b.pct / 2}%` }}
        />
      )}
    </div>
  )
}

function P({ d, empty = '-' }: { d: Dist; empty?: string }) {
  if (!d.n) return <span className="text-subtle">{empty}</span>
  return (
    <span className="tabular">
      <span className="text-fg">{dur(d.p50)}</span>
      {d.n > 1 && d.p95 != null && <span className="text-subtle"> · {dur(d.p95)}</span>}
    </span>
  )
}

function Sub({ children }: { children: ReactNode }) {
  return <div className="tabular truncate text-[12px] text-subtle">{children}</div>
}

const runs = (n: number) => `${n} run${n === 1 ? '' : 's'}`

function RepoName({ r }: { r: CompareRepo }) {
  return (
    <>
      <div className="truncate font-medium text-fg" title={r.repo}>
        {r.name}
      </div>
      <Sub>
        {r.sufficient ? (
          <>
            {Math.round(r.gha_runs_per_week)} GHA CI runs/wk · {share(r.weight_share)} of weight
          </>
        ) : (
          <span title="Needs 3 successful runs on each side">{r.insufficient_reason ?? 'not enough data'}</span>
        )}
      </Sub>
    </>
  )
}

function Cells({ r }: { r: CompareRepo }) {
  const muted = !r.sufficient
  return (
    <>
      <td className="px-2.5 py-2.5">
        <Speed ratio={r.ratio} className={cn('text-[13px]', muted && 'opacity-60')} />
        <div className="mt-1.5">
          <RatioBar ratio={r.ratio} muted={muted} />
        </div>
        <Sub>
          ok {rate(r.gha.success_rate)} GHA · {rate(r.lane.success_rate)} lane
        </Sub>
      </td>
      <td className="border-l border-row px-2.5 py-2.5">
        <P d={r.gha.run} empty="no runs" />
        <Sub>{runs(r.gha.run.n)}</Sub>
      </td>
      <td className="border-l border-row px-2.5 py-2.5">
        <P d={r.lane.warm} />
        <Sub>{runs(r.lane.warm.n)}</Sub>
      </td>
      <td className="px-2.5 py-2.5">
        <span className={cn('tabular', r.lane.cold.n ? 'text-fg' : 'text-subtle')}>{dur(r.lane.cold.p50)}</span>
        <Sub>{runs(r.lane.cold.n)}</Sub>
      </td>
      <td className="px-2.5 py-2.5">
        {r.lane.cache_hits.n ? (
          <span className="tabular text-fg">{r.lane.cache_hits.n}</span>
        ) : (
          <span className="text-subtle">0</span>
        )}
        <Sub>{r.lane.cache_hits.n ? `~${dur(r.lane.cache_hits.p50)} each` : 'none'}</Sub>
      </td>
      <td className="border-l border-row py-2.5 pr-4 pl-2.5">
        <div className="tabular">
          <span className="text-muted">GHA </span>
          <span className={r.deploy.gha.n ? 'text-fg' : 'text-subtle'}>{dur(r.deploy.gha.p50)}</span>
        </div>
        <div className="tabular">
          <span className="text-muted">Lane </span>
          <span className={r.deploy.lane.n ? 'text-fg' : 'text-subtle'}>{dur(r.deploy.lane.p50)}</span>
          {r.deploy.lane.n > 0 && <span className="text-[12px] text-subtle"> ({r.deploy.lane.n})</span>}
        </div>
      </td>
    </>
  )
}

function RepoTable({ repos }: { repos: CompareRepo[] }) {
  const ok = repos.filter((r) => r.sufficient)
  const thin = repos.filter((r) => !r.sufficient)
  return (
    <table className="hidden w-full table-fixed text-[13px] 2xl:table">
      <thead>
        <tr className="border-b border-border">
          <th className={cn(TH, 'pl-4')}>Repository</th>
          <th className={cn(TH, 'w-[180px]')}>Lane vs Actions</th>
          <th className={cn(TH, 'w-[164px] border-l border-border')}>GHA CI · p50 · p95</th>
          <th className={cn(TH, 'w-[164px] border-l border-border')}>Lane warm · p50 · p95</th>
          <th className={cn(TH, 'w-[96px]')}>Lane cold</th>
          <th className={cn(TH, 'w-[100px]')}>Cache hits</th>
          <th className={cn(TH, 'w-[168px] border-l border-border pr-4')}>Deploy · merge → healthy</th>
        </tr>
      </thead>
      <tbody>
        {ok.map((r) => (
          <tr key={r.repo} className="border-b border-row align-top last:border-0">
            <td className="min-w-0 py-2.5 pr-2.5 pl-4">
              <RepoName r={r} />
            </td>
            <Cells r={r} />
          </tr>
        ))}
        {thin.length > 0 && (
          <tr className="border-b border-row">
            <td colSpan={7} className="bg-surface-2 px-4 py-2 text-[12px] text-muted">
              Not enough data, fewer than 3 successful runs on one side; left out of every total
            </td>
          </tr>
        )}
        {thin.map((r) => (
          <tr key={r.repo} className="border-b border-row align-top text-muted last:border-0">
            <td className="min-w-0 py-2.5 pr-2.5 pl-4">
              <RepoName r={r} />
            </td>
            <Cells r={r} />
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function RepoCard({ r }: { r: CompareRepo }) {
  return (
    <li className={cn('min-w-0 bg-surface px-4 py-3.5', !r.sufficient && 'text-muted')}>
      <div className="flex min-w-0 items-baseline justify-between gap-3">
        <div className="min-w-0">
          <RepoName r={r} />
        </div>
        <Speed ratio={r.ratio} className={cn('shrink-0 text-[13px]', !r.sufficient && 'opacity-60')} />
      </div>
      <div className="mt-2">
        <RatioBar ratio={r.ratio} muted={!r.sufficient} />
      </div>
      <Sub>
        ok {rate(r.gha.success_rate)} GHA · {rate(r.lane.success_rate)} lane (raw success rate)
      </Sub>
      <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-2.5 text-[13px] sm:grid-cols-3">
        <div className="min-w-0">
          <dt className="text-[12px] text-muted">GHA CI</dt>
          <dd>
            <P d={r.gha.run} empty="no runs" />
            <Sub>{runs(r.gha.run.n)}</Sub>
          </dd>
        </div>
        <div className="min-w-0">
          <dt className="text-[12px] text-muted">Lane warm</dt>
          <dd>
            <P d={r.lane.warm} />
            <Sub>{runs(r.lane.warm.n)}</Sub>
          </dd>
        </div>
        <div className="min-w-0">
          <dt className="text-[12px] text-muted">Lane cold · cache hits</dt>
          <dd className="tabular">
            {dur(r.lane.cold.p50)} <span className="text-subtle">· {r.lane.cache_hits.n} hits</span>
          </dd>
        </div>
        <div className="min-w-0">
          <dt className="text-[12px] text-muted">Deploy · GHA / lane</dt>
          <dd className="tabular">
            {dur(r.deploy.gha.p50)} <span className="text-subtle">/</span> {dur(r.deploy.lane.p50)}
          </dd>
        </div>
      </dl>
    </li>
  )
}

function Verdict({ data }: { data: CompareOut }) {
  const t = data.totals
  const r = t.weighted_speedup
  const s = side(r)
  const saved = t.wall_min_saved_per_week
  const perWeek = data.window === '7d' ? 'this week' : 'per week'
  if (s === 'unknown') {
    return (
      <Panel bodyClassName="px-5 py-5">
        <p className="text-[20px] font-semibold tracking-[-0.01em] text-fg">Not enough data for a verdict yet</p>
        <p className="mt-1 text-[13px] text-muted">
          {t.sufficient} of {t.repos} repositories have 3 or more successful runs on both lanes in this window.
        </p>
      </Panel>
    )
  }
  return (
    <Panel bodyClassName="px-5 py-5">
      <p className="text-[12px] text-muted">Overall, CI on the lane vs GitHub Actions</p>
      <p className="mt-1 text-[28px] leading-9 font-semibold tracking-[-0.02em] text-balance text-fg">
        <span className={INK[s]}>{s === 'even' ? `About even (${(r as number).toFixed(2)}×)` : speedLabel(r)}</span>
        {Math.abs(saved) >= 1 && (
          <span className="text-fg-2">
            {' '}
            · {saved >= 0 ? 'saves' : 'adds'} ~{minutes(saved)}/week of waiting
          </span>
        )}
      </p>
      <p className="mt-2 max-w-[78ch] text-[13px] text-pretty text-muted">
        As if each of the {Math.round(t.gha_runs_per_week).toLocaleString('en-US')} GitHub Actions CI runs {perWeek} had
        run on the lane, at each repository's median (run + queue), across the {t.sufficient} repositories with enough
        data. The typical repository: <Speed ratio={t.median_ratio} /> (median of per-repo ratios); {t.faster} faster,{' '}
        {t.slower} slower, {t.sufficient - t.faster - t.slower} about even.
      </p>
      {t.top_repo && t.top_share != null && t.top_share >= 0.25 && t.weighted_without_top != null && (
        <p className="mt-1.5 max-w-[78ch] text-[13px] text-pretty text-muted">
          <span className="text-fg">{t.top_repo}</span> carries {share(t.top_share)} of that weight (many long runs);
          without it the rest is <Speed ratio={t.weighted_without_top} />.
        </p>
      )}
    </Panel>
  )
}

function Supporting({ data }: { data: CompareOut }) {
  const t = data.totals
  return (
    <KpiRow>
      <Kpi
        label="Typical repository"
        value={<Speed ratio={t.median_ratio} />}
        hint={`median of ${t.sufficient} per-repo ratios`}
      />
      <Kpi
        label="Faster · slower"
        value={
          <span className="tabular">
            <span className="text-ok-ink">{t.faster}</span>
            <span className="text-subtle"> · </span>
            <span className="text-warn-ink">{t.slower}</span>
          </span>
        }
        hint={`of ${t.sufficient} repos with data (${t.repos - t.sufficient} without)`}
      />
      <Kpi
        label="CI machine time / week"
        value={
          <span className="tabular">
            {minutes(t.machine_min_per_week_lane)}
            <span className="text-[14px] font-normal text-subtle"> lane</span>
          </span>
        }
        hint={`vs ${minutes(t.machine_min_per_week_gha)} on GitHub Actions, same runs at each median`}
      />
      <Kpi
        label="GitHub Actions minutes avoided / week"
        value={
          <span className="tabular">
            ~{Math.round(t.gha_minutes_per_week).toLocaleString('en-US')}
            <span className="text-[14px] font-normal text-subtle"> min</span>
          </span>
        }
        hint={`≈ ${usd(t.usd_avoided_per_week)}/week at $${t.usd_per_min}/min if every CI + deploy run moved to the lane`}
      />
    </KpiRow>
  )
}

export function ComparePage() {
  const [days, setDays] = useRange('days', [7, 30], 7)
  const window: CompareWindow = days === 30 ? '30d' : '7d'
  const { data, isLoading, isFetching } = useCompare(window)
  const now = useNow(30_000)
  return (
    <>
      <PageHeader
        title="Lane vs GitHub Actions"
        subtitle="Is CI faster on the lane? Every lane repository, the same window on both sides"
        actions={<RangeControl value={days} onChange={setDays} options={RANGE} />}
      />
      <PageBody className={cn('space-y-5 transition-opacity', isFetching && !isLoading && 'opacity-70')}>
        {isLoading || !data ? (
          <>
            <Skeleton className="h-[150px] w-full" />
            <Skeleton className="h-[88px] w-full" />
            <Skeleton className="h-[420px] w-full" />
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
            <Verdict data={data} />
            <Supporting data={data} />
            <Panel
              title="Per repository, by speed-up"
              aside={
                data.gha_synced_at ? (
                  <span>
                    GitHub Actions synced <Time iso={data.gha_synced_at} now={now} />
                  </span>
                ) : (
                  <span>GitHub Actions sync in progress</span>
                )
              }
            >
              <RepoTable repos={data.repos} />
              <ul className="grid grid-cols-1 gap-px bg-border md:grid-cols-2 2xl:hidden">
                {data.repos.map((r) => (
                  <RepoCard key={r.repo} r={r} />
                ))}
              </ul>
            </Panel>
            <HistoryNote since={data.collecting_since}>
              Ratio = (GitHub Actions run p50 + queue p50) ÷ (lane run p50 + queue p50), successful runs only, counted
              by creation time. GitHub Actions: the repo&apos;s CI workflows, run start → last update; GitHub stamps a
              run&apos;s start at creation, so runner wait is inside the run time and the queue reads ~0. Lane: the
              Woodpecker CI workflows&apos; wall time, queue = pipeline created → CI start; cold = dependency cache
              miss, warm = checks ran on a warm cache; cache hits (every call cached, an identical tree, seconds) are
              shown apart and never count as warm or in any ratio. Overall = Σ runs × GitHub Actions time ÷ Σ runs ×
              lane time, weighted by each repo&apos;s GitHub Actions CI runs in the window. Deploy = merge → healthy:
              GitHub Actions deploy workflow (push runs) created → done; lane = pipeline created → Roadrunner deploy done
              (it waits for CI; lane deploys are rare, drills and outages only). Success rates (ok %) are raw: test failures,
              flakes and infra failures alike. Minutes avoided = run time of every completed CI and deploy run on
              GitHub Actions, priced at ${data.totals.usd_per_min}/min ({data.totals.price_source}). GitHub bills each
              parallel job, rounds up to the minute and doesn&apos;t bill self-hosted runners, so the real bill differs;
              this is an estimate.
            </HistoryNote>
          </>
        )}
      </PageBody>
    </>
  )
}
