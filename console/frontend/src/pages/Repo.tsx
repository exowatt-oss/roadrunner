/** One repository: health, speed, trend, deploys on both lanes, Roadrunner readiness. */
import type { ReactNode } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { ArrowUpRight, Check, CircleAlert, ShieldCheck, ShieldOff, X } from 'lucide-react'

import { useFleetNow, useRepoInsights, type FailsafeReadiness, type RepoInsightsOut, type RepoTile } from '@/api/console'
import type { LaneStats, Quantiles } from '@/api/analytics'
import { DeployRail, RunScatter } from '@/components/repoCharts'
import { RecentStrip, RepoGlyph, TargetChip } from '@/components/run'
import { Button, ExtLink, PageBody, PageHeader, Panel, Segmented, Skeleton } from '@/components/ui'
import { cn, formatDuration, formatPercent, formatRelative, shortSha } from '@/lib/format'
import { repoShort, TRIGGER_LABEL } from '@/lib/runs'
import type { Trigger } from '@/api/types'
import { useNow } from '@/lib/useNow'
import { LaneBadge, SectionTitle } from '@/pages/Now'
import { RunsPage } from '@/pages/Runs'

const HEALTH = {
  healthy: { label: 'Healthy', cls: 'text-ok-ink', dot: 'bg-ok' },
  flaky: { label: 'Flaky', cls: 'text-warn-ink', dot: 'bg-warn' },
  failing: { label: 'Main is red', cls: 'text-fail-ink', dot: 'bg-fail' },
  idle: { label: 'Idle', cls: 'text-subtle', dot: 'bg-idle' },
}

export function RepoPage() {
  const params = useParams()
  const repoId = Number(params.repoId)
  const [sp, setSp] = useSearchParams()
  const days = [7, 14, 30].includes(Number(sp.get('days'))) ? Number(sp.get('days')) : 30
  const q = useRepoInsights(repoId, days)
  const tile = useFleetNow().data?.repos.find((t) => t.repo.id === repoId)
  const now = useNow(5_000)
  const d = q.data
  const repo = d?.repo
  return (
    <>
      <PageHeader
        title="Repository"
        crumbs={[{ label: 'Repositories', to: '/repos' }, { label: repo ? repoShort(repo.full_name) : `#${repoId}` }]}
        actions={
          <>
            <LaneBadge className="hidden md:inline-flex" />
            <Segmented
              label="Range"
              value={days}
              onChange={(v) => setSp(v === 30 ? {} : { days: String(v) }, { replace: true })}
              options={[
                { value: 7, label: '7d' },
                { value: 14, label: '14d' },
                { value: 30, label: '30d' },
              ]}
            />
            {repo?.forge_url && (
              <Button href={repo.forge_url} title="Open on GitHub">
                GitHub
                <ArrowUpRight className="h-3.5 w-3.5 text-subtle" aria-hidden />
              </Button>
            )}
          </>
        }
      />
      <PageBody className="page-in space-y-6">
        {!d || !repo ? (
          <RepoSkeleton />
        ) : (
          <>
            <Hero d={d} tile={tile} now={now} />
            <div className="grid min-w-0 gap-6 xl:grid-cols-[minmax(0,1.6fr)_minmax(0,1fr)]">
              <Panel title="Every run" aside={<span className="tabular">{d.points.length} finished · log scale</span>} bodyClassName="p-4">
                <RunScatter
                  repoId={repoId}
                  points={d.points}
                  t0={Math.max(Date.parse(d.since), d.points.length ? Date.parse(d.points[0].at) - 3 * 3_600_000 : 0)}
                  t1={Date.parse(d.until)}
                />
              </Panel>
              <Readiness r={d.failsafe} now={now} repoId={repoId} />
            </div>
            <div className="grid min-w-0 gap-6 xl:grid-cols-[minmax(0,1.6fr)_minmax(0,1fr)]">
              <Deploys d={d} now={now} repoId={repoId} />
              <Compare d={d} />
            </div>
            {d.steps.length > 0 && <Steps d={d} />}
            <section className="min-w-0">
              <SectionTitle title="Runs" />
              <RunsPage repoId={repoId} embedded />
            </section>
          </>
        )}
        {d?.problems.map((p) => (
          <p key={p} className="text-[12px] text-warn-ink">
            {p}
          </p>
        ))}
      </PageBody>
    </>
  )
}

// ----------------------------------------------------------------- hero

function Hero({ d, tile, now }: { d: RepoInsightsOut; tile?: RepoTile; now: number }) {
  const h = HEALTH[d.health.state] ?? HEALTH.idle
  const [owner, name] = d.repo.full_name.split('/')
  return (
    <section className="min-w-0 rounded-[12px] border border-border bg-surface p-5 shadow-card lg:p-6">
      <div className="flex min-w-0 flex-wrap items-start gap-4">
        <RepoGlyph repo={d.repo.full_name} size="xl" />
        <div className="min-w-0 flex-1">
          <div className="text-[12.5px] text-muted">{owner}</div>
          <h1 className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 text-[26px] leading-tight font-semibold tracking-[-0.025em] text-fg">
            <span className="min-w-0 truncate">{name}</span>
            <TargetChip target={d.repo.target} className="h-[20px] text-[11px]" />
          </h1>
          <p className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[13px] text-muted">
            <span className={cn('h-2 w-2 rounded-full', h.dot)} aria-hidden />
            <span className={cn('font-medium', h.cls)}>{h.label}</span>
            <span>·</span>
            <span className="tabular">{formatPercent(d.health.success_rate_7d)} success over 7 days</span>
            {d.health.last_main_number != null && (
              <>
                <span>·</span>
                <Link to={`/pipelines/${d.repo.id}/${d.health.last_main_number}`} className="hover:text-fg">
                  main {d.health.last_main_status === 'success' ? 'green' : d.health.last_main_status} at #{d.health.last_main_number}, {formatRelative(d.health.last_main_at, now)}
                </Link>
              </>
            )}
            {d.health.failing_streak > 1 && <span className="text-fail-ink">· {d.health.failing_streak} failures in a row</span>}
          </p>
        </div>
        {tile && <RecentStrip runs={tile.strip} height={40} className="hidden md:flex" />}
      </div>
      <dl className="mt-6 grid grid-cols-2 gap-x-6 gap-y-5 sm:grid-cols-3 lg:grid-cols-6">
        <Q label="PR checks" q={d.ci_pr} />
        <Q label="Push CI" q={d.ci_main} />
        <Q label="Roadrunner deploy" q={d.deploy} accent />
        <Q label="Queue wait" q={d.queue} />
        <div className="min-w-0">
          <dt className="text-[12px] text-muted">Runs · {d.days}d</dt>
          <dd className="tabular mt-0.5 text-[22px] leading-7 font-semibold tracking-[-0.02em] text-fg">{d.runs}</dd>
          <dd className="text-[11.5px] text-subtle">{d.health.runs_7d} in the last 7 days</dd>
        </div>
        <CacheMix d={d} />
      </dl>
    </section>
  )
}

function Q({ label, q, accent = false }: { label: string; q: Quantiles; accent?: boolean }) {
  return (
    <div className="min-w-0">
      <dt className="flex items-center gap-1.5 text-[12px] whitespace-nowrap text-muted">
        {accent && <span className="h-1.5 w-1.5 rounded-full bg-shipped" aria-hidden />}
        {label}
      </dt>
      <dd className="tabular mt-0.5 text-[22px] leading-7 font-semibold tracking-[-0.02em] text-fg">
        {formatDuration(q.p50)}
      </dd>
      <dd className="tabular text-[11.5px] text-subtle">{q.n ? `p95 ${formatDuration(q.p95)} · n=${q.n}` : 'no runs'}</dd>
    </div>
  )
}

function CacheMix({ d }: { d: RepoInsightsOut }) {
  const parts = [
    { k: 'cold', n: d.ci_cold.n, cls: 'bg-bar-strong', label: 'cold' },
    { k: 'warm', n: d.ci_warm.n, cls: 'bg-bar/60', label: 'warm' },
    { k: 'cached', n: d.ci_cached.n, cls: 'bg-ok/70', label: 'cached' },
  ]
  const total = parts.reduce((a, p) => a + p.n, 0)
  return (
    <div className="min-w-0">
      <dt className="text-[12px] text-muted">Cache</dt>
      <dd className="mt-2 flex h-2 overflow-hidden rounded-full bg-track" role="img" aria-label={parts.map((p) => `${p.n} ${p.label}`).join(', ')}>
        {parts.map((p) => (p.n ? <span key={p.k} className={p.cls} style={{ width: `${(p.n / total) * 100}%` }} /> : null))}
      </dd>
      <dd className="tabular mt-1.5 text-[11.5px] text-subtle">
        {total ? parts.map((p) => `${p.n} ${p.label}`).join(' · ') : 'no CI runs'}
      </dd>
    </div>
  )
}

// ----------------------------------------------------------------- readiness

function Readiness({ r, now, repoId }: { r: FailsafeReadiness; now: number; repoId: number }) {
  return (
    <Panel
      title={
        <span className="inline-flex items-center gap-2">
          {r.ready ? <ShieldCheck className="h-4 w-4 text-ok" aria-hidden /> : <ShieldOff className="h-4 w-4 text-warn" aria-hidden />}
          Roadrunner readiness
        </span>
      }
      aside={<span className={cn('font-medium', r.ready ? 'text-ok-ink' : 'text-warn-ink')}>{r.ready ? 'Ready' : 'Not ready'}</span>}
    >
      <ul className="divide-y divide-border text-[13px]">
        <Check1 ok={r.watched} label="Outage watcher guards it">
          {r.deploy_workflows.length ? <span className="mono text-[11.5px]">{r.deploy_workflows.join(', ')}</span> : 'not in WATCH_REPOS'}
        </Check1>
        <Check1 ok={r.interlock === 'armed'} label="Interlock">
          {r.interlock}
        </Check1>
        <Check1 ok={r.switch == null ? null : true} label="Deploy switch">
          {r.switch == null ? 'unknown' : (
            <span className={r.switch === 'on' ? 'font-medium text-warn-ink' : ''}>
              ci_failsafe_deploy {r.switch}
              {r.switch_at && <span className="text-subtle"> · {formatRelative(r.switch_at, now)}</span>}
            </span>
          )}
        </Check1>
        <Check1 ok={!!r.target} label="Deploy target">
          {r.target ? <TargetChip target={r.target} /> : 'unknown'}
        </Check1>
        <Check1 ok={!!r.last_deploy_number} label="Last Roadrunner deploy">
          {r.last_deploy_number ? (
            <Link to={`/pipelines/${repoId}/${r.last_deploy_number}`} className="hover:underline">
              #{r.last_deploy_number}
              {r.last_deploy_trigger && <span className="text-muted"> · {TRIGGER_LABEL[r.last_deploy_trigger as Trigger] ?? r.last_deploy_trigger}</span>}
              <span className="text-subtle"> · {formatRelative(r.last_deploy_at, now)}</span>
            </Link>
          ) : (
            'never'
          )}
        </Check1>
      </ul>
      {r.gaps.length > 0 && (
        <div className="space-y-1 border-t border-border px-4 py-3">
          {r.gaps.map((g) => (
            <p key={g} className="flex gap-2 text-[12px] text-warn-ink">
              <CircleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
              {g}
            </p>
          ))}
        </div>
      )}
    </Panel>
  )
}

function Check1({ ok, label, children }: { ok: boolean | null; label: string; children: ReactNode }) {
  return (
    <li className="flex min-w-0 items-center gap-3 px-4 py-2.5">
      <span
        className={cn(
          'inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full',
          ok == null ? 'bg-selected text-subtle' : ok ? 'bg-ok-soft text-ok-ink' : 'bg-warn-soft text-warn-ink',
        )}
        aria-hidden
      >
        {ok == null ? <span className="h-1 w-1 rounded-full bg-current" /> : ok ? <Check className="h-2.5 w-2.5" strokeWidth={3} /> : <X className="h-2.5 w-2.5" strokeWidth={3} />}
      </span>
      <span className="shrink-0 text-muted">{label}</span>
      <span className="ml-auto min-w-0 truncate text-right text-fg-2">{children}</span>
    </li>
  )
}

// ----------------------------------------------------------------- deploys

function Deploys({ d, now, repoId }: { d: RepoInsightsOut; now: number; repoId: number }) {
  const gha = d.deploys.filter((e) => e.lane === 'github-actions' && e.outcome === 'deployed').length
  const wp = d.deploys.filter((e) => e.lane === 'woodpecker' && e.outcome === 'deployed').length
  return (
    <Panel
      title="Production deploys"
      aside={
        <span className="tabular inline-flex items-center gap-1.5">
          <span className="h-2 w-2 rotate-45 rounded-[1px] bg-bar-strong" aria-hidden />
          {gha} via GitHub Actions
          <span className="ml-2 h-2 w-2 rounded-full bg-shipped" aria-hidden />
          {wp} via Roadrunner
        </span>
      }
    >
      <div className="px-4 pt-4">
        <DeployRail events={d.deploys} t0={Date.parse(d.since)} t1={Date.parse(d.until)} />
      </div>
      {d.deploys.length > 0 ? (
        <ul className="mt-2 divide-y divide-border border-t border-border">
          {d.deploys.slice(0, 8).map((e, i) => (
            <li key={i} className="grid min-w-0 grid-cols-[10px_minmax(0,1fr)_auto] items-center gap-x-3 px-4 py-2 text-[12.5px] sm:grid-cols-[10px_minmax(0,1fr)_72px_64px_auto]">
              <span
                className={cn(
                  'h-2 w-2',
                  e.lane === 'github-actions' ? 'rotate-45 rounded-[1px]' : 'rounded-full',
                  e.outcome === 'failed' ? 'bg-fail' : e.outcome !== 'deployed' ? 'bg-idle' : e.lane === 'github-actions' ? 'bg-bar-strong' : 'bg-shipped',
                )}
                aria-hidden
              />
              <span className="min-w-0 truncate">
                {e.lane === 'woodpecker' ? (
                  <Link to={`/pipelines/${repoId}/${e.number}`} className="text-fg hover:underline">
                    Roadrunner #{e.number}
                    {e.trigger && e.trigger !== 'webhook' && <span className="text-muted"> · {TRIGGER_LABEL[e.trigger as Trigger] ?? e.trigger}</span>}
                  </Link>
                ) : (
                  <ExtLink href={e.url} className="text-fg">
                    {e.workflow ?? 'GitHub Actions'}
                  </ExtLink>
                )}
                {e.outcome !== 'deployed' && <span className={e.outcome === 'failed' ? 'text-fail-ink' : 'text-muted'}> · {e.outcome}</span>}
              </span>
              <span className="mono hidden text-[11px] text-subtle sm:block">{shortSha(e.sha)}</span>
              <span className="tabular hidden text-right text-fg-2 sm:block">{formatDuration(e.duration_s)}</span>
              <span className="tabular text-right text-[11.5px] text-subtle">{formatRelative(e.at, now)}</span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="px-4 pb-4 text-[13px] text-muted">No production deploys in this range.</p>
      )}
    </Panel>
  )
}

// ----------------------------------------------------------------- compare

function Compare({ d }: { d: RepoInsightsOut }) {
  const c = d.compare
  if (!c) return <Panel title="GitHub Actions vs Woodpecker"><p className="p-4 text-[13px] text-muted">No GitHub Actions history yet.</p></Panel>
  return (
    <Panel title="GitHub Actions vs Woodpecker" aside={<span>p50, successful runs</span>}>
      <div className="space-y-5 p-4">
        <Duel label="CI" a={c.gha_ci} b={c.wp_ci_ran.n ? c.wp_ci_ran : c.wp_ci} bNote={c.wp_ci_cached ? `${c.wp_ci_cached} fully cached runs excluded` : undefined} />
        <Duel label="Deploy" a={c.gha_deploy} b={c.wp_deploy} shipped />
      </div>
    </Panel>
  )
}

function Duel({ label, a, b, bNote, shipped = false }: { label: string; a: LaneStats; b: LaneStats; bNote?: string; shipped?: boolean }) {
  const max = Math.max(a.p50 ?? 0, b.p50 ?? 0, 1)
  const ratio = a.p50 && b.p50 ? a.p50 / b.p50 : null
  return (
    <div className="min-w-0">
      <div className="mb-2 flex items-baseline justify-between gap-3">
        <span className="text-[13px] font-medium text-fg">{label}</span>
        {ratio != null && (
          <span className="tabular text-[12px] text-muted">
            Woodpecker {ratio >= 1 ? `${ratio.toFixed(ratio >= 10 ? 0 : 1)}× faster` : `${(1 / ratio).toFixed(1)}× slower`}
          </span>
        )}
      </div>
      <Lane name="GitHub Actions" s={a} max={max} cls="bg-bar/55" />
      <Lane name="Woodpecker" s={b} max={max} cls={shipped ? 'bg-shipped' : 'bg-series-wp'} />
      {bNote && <p className="mt-1 text-[11.5px] text-subtle">{bNote}</p>}
    </div>
  )
}

function Lane({ name, s, max, cls }: { name: string; s: LaneStats; max: number; cls: string }) {
  return (
    <div className="grid grid-cols-[104px_minmax(0,1fr)_60px] items-center gap-2 py-1 text-[12px]">
      <span className="truncate text-muted">{name}</span>
      <span className="h-2 overflow-hidden rounded-full bg-track">
        {s.p50 != null && <span className={cn('block h-full rounded-full', cls)} style={{ width: `${Math.max(2, (s.p50 / max) * 100)}%` }} />}
      </span>
      <span className="tabular text-right text-fg-2" title={s.n ? `n=${s.n} · p95 ${formatDuration(s.p95)} · success ${formatPercent(s.success_rate)}` : 'no runs'}>
        {s.n ? formatDuration(s.p50) : '-'}
      </span>
    </div>
  )
}

// ----------------------------------------------------------------- steps

function Steps({ d }: { d: RepoInsightsOut }) {
  const steps = d.steps.filter((s) => s.step !== 'clone')
  const max = Math.max(1, ...steps.map((s) => s.p95 ?? s.p50 ?? 0))
  return (
    <Panel title="Step timings" aside={<span>p50 bar · p95 whisker · successful runs</span>}>
      <ul className="divide-y divide-border">
        {steps.map((s) => (
          <li key={`${s.workflow}/${s.step}`} className="grid min-w-0 grid-cols-[minmax(0,140px)_minmax(0,1fr)_96px] items-center gap-3 px-4 py-2 text-[12.5px] sm:grid-cols-[minmax(0,220px)_minmax(0,1fr)_120px]">
            <span className="min-w-0 truncate">
              <span className="text-subtle">{s.workflow} / </span>
              <span className="text-fg">{s.step}</span>
            </span>
            <span className="relative h-3">
              <span className="absolute top-1/2 h-px -translate-y-1/2 bg-border-strong" style={{ left: 0, width: `${((s.p95 ?? 0) / max) * 100}%` }} />
              <span className="absolute top-1/2 h-2.5 w-px -translate-y-1/2 bg-fg-2/60" style={{ left: `${((s.p95 ?? 0) / max) * 100}%` }} />
              <span className={cn('absolute inset-y-0.5 left-0 rounded-[2px]', /deploy|failsafe/.test(s.step) ? 'bg-shipped/80' : 'bg-bar/60')} style={{ width: `${Math.max(0.8, ((s.p50 ?? 0) / max) * 100)}%` }} />
            </span>
            <span className="tabular text-right text-fg-2">
              {formatDuration(s.p50)} <span className="text-subtle">/ {formatDuration(s.p95)}</span>
            </span>
          </li>
        ))}
      </ul>
    </Panel>
  )
}

function RepoSkeleton() {
  return (
    <div className="space-y-6" aria-busy="true">
      <Skeleton className="h-[210px] rounded-[12px]" />
      <div className="grid gap-6 xl:grid-cols-[minmax(0,1.6fr)_minmax(0,1fr)]">
        <Skeleton className="h-[300px] rounded-[10px]" />
        <Skeleton className="h-[300px] rounded-[10px]" />
      </div>
    </div>
  )
}
