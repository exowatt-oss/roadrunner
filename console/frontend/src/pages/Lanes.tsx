import { useLanes, type LanesOut, type LaneStats } from '@/api/analytics'
import { HistoryNote, NotConfigured, RangeControl } from '@/components/analytics'
import { Dumbbell, LegendItem } from '@/components/charts'
import { PageBody, PageHeader, Panel, Skeleton, Time } from '@/components/ui'
import { SERIES } from '@/lib/chartColors'
import { cn } from '@/lib/format'
import { dur, rate, useRange } from '@/lib/range'
import { useNow } from '@/lib/useNow'

const RANGE = [
  { value: 7, label: '7 days' },
  { value: 30, label: '30 days' },
]

type LaneRepo = LanesOut['repos'][number]

const TH = 'px-2.5 py-2 text-[12px] font-normal text-muted'

function Stats({ s, deploy = false }: { s: LaneStats; deploy?: boolean }) {
  if (!s.n) return <span className="text-subtle">{deploy ? 'none' : 'no runs'}</span>
  return (
    <div className="tabular min-w-0">
      <div>
        <span className="text-fg">{dur(s.p50)}</span>
        {s.p95 != null && s.n > 1 && <span className="text-subtle"> · {dur(s.p95)}</span>}
      </div>
      <div className="text-[12px] text-subtle">
        {s.n} run{s.n === 1 ? '' : 's'}
        {s.finished ? ` · ${rate(s.success_rate)} ok` : ''}
      </div>
    </div>
  )
}

function Speedup({ a, b }: { a?: number | null; b?: number | null }) {
  if (!a || !b) return <span className="text-subtle">-</span>
  const k = a / b
  return (
    <span className={cn('tabular', k >= 1 ? 'text-fg' : 'text-warn-ink')}>
      {k >= 1 ? `${k >= 10 ? Math.round(k) : k.toFixed(1)}× faster` : `${(1 / k).toFixed(1)}× slower`}
    </span>
  )
}

function LaneTable({ repos }: { repos: LaneRepo[] }) {
  return (
    <table className="hidden w-full table-fixed text-[13px] xl:table">
      <thead>
        <tr className="border-b border-border">
          <th className={cn(TH, 'pl-4 text-left')} rowSpan={2}>
            Repository
          </th>
          <th className={cn(TH, 'border-l border-border text-left')} colSpan={3}>
            CI · p50 · p95, successful runs
          </th>
          <th className={cn(TH, 'border-l border-border pr-4 text-left')} colSpan={2}>
            Deploy · p50
          </th>
        </tr>
        <tr className="border-b border-border">
          <th className={cn(TH, 'w-[150px] border-l border-border text-left')}>
            <LegendItem color={SERIES.gha} label="GitHub Actions" kind="dot" />
          </th>
          <th className={cn(TH, 'w-[170px] text-left')}>
            <LegendItem color={SERIES.wp} label="Woodpecker (ran)" kind="dot" />
          </th>
          <th className={cn(TH, 'w-[104px] text-left')}>Woodpecker vs GHA</th>
          <th className={cn(TH, 'w-[150px] border-l border-border text-left')}>GitHub Actions</th>
          <th className={cn(TH, 'w-[150px] pr-4 text-left')}>Roadrunner</th>
        </tr>
      </thead>
      <tbody>
        {repos.map((r) => (
          <tr key={r.repo} className="border-b border-row align-top last:border-0">
            <td className="min-w-0 py-2.5 pr-2.5 pl-4">
              <div className="truncate font-medium text-fg" title={r.repo}>
                {r.name}
              </div>
              <div className="mono truncate text-[11.5px] text-subtle" title="GitHub Actions workflows compared">
                {[...r.gha_ci.workflows, ...r.gha_deploy.workflows].join(' · ') || 'no CI / deploy workflow matched'}
              </div>
            </td>
            <td className="border-l border-row px-2.5 py-2.5">
              <Stats s={r.gha_ci} />
            </td>
            <td className="px-2.5 py-2.5">
              <Stats s={r.wp_ci_ran} />
              {r.wp_ci_cached > 0 && <div className="text-[12px] text-subtle">+{r.wp_ci_cached} fully cached</div>}
            </td>
            <td className="px-2.5 py-2.5">
              <Speedup a={r.gha_ci.p50} b={r.wp_ci_ran.p50} />
            </td>
            <td className="border-l border-row px-2.5 py-2.5">
              <Stats s={r.gha_deploy} deploy />
            </td>
            <td className="py-2.5 pr-4 pl-2.5">
              <Stats s={r.wp_deploy} deploy />
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function LaneCards({ repos }: { repos: LaneRepo[] }) {
  return (
    <ul className="grid grid-cols-1 gap-px bg-border md:grid-cols-2 xl:hidden">
      {repos.map((r) => (
        <li key={r.repo} className="min-w-0 bg-surface px-4 py-3.5">
          <div className="flex min-w-0 items-baseline justify-between gap-3">
            <span className="truncate font-medium text-fg">{r.name}</span>
            <span className="shrink-0 text-[12px]">
              <Speedup a={r.gha_ci.p50} b={r.wp_ci_ran.p50} />
            </span>
          </div>
          <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-3 text-[13px]">
            <div className="min-w-0">
              <dt className="text-[12px] text-muted">CI · GitHub Actions</dt>
              <dd className="mt-0.5">
                <Stats s={r.gha_ci} />
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-[12px] text-muted">CI · Woodpecker (ran)</dt>
              <dd className="mt-0.5">
                <Stats s={r.wp_ci_ran} />
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-[12px] text-muted">Deploy · GitHub Actions</dt>
              <dd className="mt-0.5">
                <Stats s={r.gha_deploy} deploy />
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-[12px] text-muted">Deploy · Roadrunner</dt>
              <dd className="mt-0.5">
                <Stats s={r.wp_deploy} deploy />
              </dd>
            </div>
          </dl>
        </li>
      ))}
    </ul>
  )
}

export function LanesPage() {
  const [days, setDays] = useRange('days', [7, 30], 7)
  const { data, isLoading, isFetching } = useLanes(days)
  const now = useNow(30_000)
  const ci = (data?.repos ?? []).filter((r) => r.gha_ci.p50 || r.wp_ci_ran.p50)
  const deploy = (data?.repos ?? []).filter((r) => r.gha_deploy.p50 || r.wp_deploy.p50)
  return (
    <>
      <PageHeader
        title="GitHub Actions vs Woodpecker"
        subtitle="The same repos on both lanes, side by side"
        actions={<RangeControl value={days} onChange={setDays} options={RANGE} />}
      />
      <PageBody className={cn('space-y-5 transition-opacity', isFetching && !isLoading && 'opacity-70')}>
        {isLoading || !data ? (
          <>
            <Skeleton className="h-[320px] w-full" />
            <Skeleton className="h-[360px] w-full" />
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
            <div className="grid min-w-0 gap-5 2xl:grid-cols-2">
              <Panel title="CI duration, median" bodyClassName="px-4 pt-3 pb-4">
                <Dumbbell
                  caption="Successful runs; Woodpecker counts only runs that did work"
                  ariaLabel="Median CI duration per repository on GitHub Actions and Woodpecker"
                  aLabel="GitHub Actions"
                  bLabel="Woodpecker"
                  rows={ci.map((r) => ({ key: r.repo, label: r.name, a: r.gha_ci.p50, b: r.wp_ci_ran.p50 }))}
                />
              </Panel>
              <Panel title="Deploy duration, median" bodyClassName="px-4 pt-3 pb-4">
                <Dumbbell
                  caption="GitHub Actions deploy workflows vs real Roadrunner deploys"
                  ariaLabel="Median deploy duration per repository on GitHub Actions and Roadrunner"
                  aLabel="GitHub Actions"
                  bLabel="Roadrunner"
                  rows={deploy.map((r) => ({
                    key: r.repo,
                    label: r.name,
                    a: r.gha_deploy.p50,
                    b: r.wp_deploy.p50,
                    note: r.wp_deploy.n ? undefined : 'no Roadrunner deploy',
                  }))}
                />
              </Panel>
            </div>

            <Panel
              title="Per repository"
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
              <LaneTable repos={data.repos} />
              <LaneCards repos={data.repos} />
            </Panel>

            <HistoryNote since={data.collecting_since}>
              GitHub Actions: CI workflows (ci / test / tests / pr-checks) and deploy workflows (deploy-app, ecr-image,
              deploy) from the GitHub API, run start → completion; pull-request runs of deploy workflows are left out.
              Woodpecker: CI workflows' wall time; fully cached runs (identical tree) are counted beside, not in the
              median. Roadrunner deploys are runs where the lane deployed.
            </HistoryNote>
          </>
        )}
      </PageBody>
    </>
  )
}
