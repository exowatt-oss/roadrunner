/**
 * A run, told as a story: what it was, what happened, where the time went,
 * what was cached, what failed and why, what shipped, then the full trace and
 * logs one click away.
 */
import { useMemo, type ReactNode } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { useQueries } from '@tanstack/react-query'
import { ArrowUpRight, CircleCheck, CircleX, Gauge, History, Layers, ScrollText, Zap } from 'lucide-react'

import { fetchApi } from '@/api/client'
import { useRunContext, type RunContextOut, type Typical } from '@/api/console'
import { isActive, usePipeline, useStepLogs, useTraceSearch } from '@/api/hooks'
import type { PipelineDetail, Step, Trace, TraceOut } from '@/api/types'
import { KindBadge, RepoGlyph, TargetChip } from '@/components/run'
import { StatusBadge, StatusIcon } from '@/components/status'
import { Button, ExtLink, PageBody, PageHeader, Panel, Skeleton, UpstreamNotice } from '@/components/ui'
import { addMinutes, cn, formatDuration, formatMs, formatRelative, shortSha } from '@/lib/format'
import {
  criticalPath,
  matchTraces,
  mergeStats,
  opLabel,
  PHASE_LABEL,
  PHASE_VAR,
  phaseStats,
  phaseTimeline,
  slowestOp,
  type Phase,
  type PhaseStat,
  type Segment,
} from '@/lib/phases'
import { deployVerdict, KIND, kindOf, liveProgress, repoShort, SETTLE_MS, triggerText, vsTypical } from '@/lib/runs'
import { buildTree } from '@/lib/trace'
import { useNow } from '@/lib/useNow'
import { StepsView, TraceView } from '@/pages/PipelineDetail'
import { LaneBadge } from '@/pages/Now'

type Tab = 'trace' | 'steps'

const FAILED = new Set(['failure', 'error', 'killed'])

// ----------------------------------------------------------------- data

interface StoryTraces {
  loading: boolean
  problem: string | null
  traces: Trace[]
  byStep: Map<number, Trace>
}

function useStoryTraces(p: PipelineDetail | null, now: number): StoryTraces {
  const running = !!p && isActive(p.status)
  const finishedAt = p?.finished ? Date.parse(p.finished) : NaN
  const live = running || (Number.isFinite(finishedAt) && now - finishedAt < SETTLE_MS)
  const search = useTraceSearch(
    {
      sha: p?.commit,
      repo: p?.repo,
      pipeline: p?.number,
      since: addMinutes(p?.created ?? p?.started, -15),
      until: p && isActive(p.status) ? null : addMinutes(p?.finished ?? p?.started ?? p?.created, 20),
      live,
    },
    !!p?.commit,
  )
  const ids = (search.data?.traces ?? []).slice(0, 10).map((t) => t.trace_id)
  const results = useQueries({
    queries: ids.map((id) => ({
      queryKey: ['trace', id, live],
      queryFn: () => fetchApi<TraceOut>(`/traces/${id}?live=${live}`),
      refetchInterval: live ? 5_000 : (false as const),
      staleTime: live ? 2_000 : 5 * 60_000,
    })),
  })
  const traces = results.map((r) => r.data?.trace).filter((t): t is Trace => !!t)
  const steps = useMemo(() => p?.workflows.flatMap((w) => w.steps) ?? [], [p?.workflows])
  const key = traces.map((t) => `${t.trace_id}:${t.spans.length}`).join(',')
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const byStep = useMemo(() => matchTraces(steps, traces), [steps, key])
  const problem =
    search.data?.problem?.detail ??
    (search.error ? String(search.error) : null) ??
    results.map((r) => r.data?.problem?.detail ?? (r.error ? String(r.error) : null)).find(Boolean) ??
    null
  return { loading: search.isLoading || results.some((r) => r.isLoading), problem, traces, byStep }
}

// ----------------------------------------------------------------- page

export function RunStoryPage() {
  const params = useParams()
  const repoId = Number(params.repoId)
  const number = Number(params.number)
  const { data, isLoading, refetch } = usePipeline(repoId, number)
  const now = useNow(1_000)
  const p = data?.pipeline ?? null
  const live = !!p && isActive(p.status)
  const ctx = useRunContext(repoId, number, live).data
  const story = useStoryTraces(p, now)
  const [search, setSearch] = useSearchParams()
  const tabParam = search.get('tab')
  const stepParam = Number(search.get('step'))
  const stepId = Number.isInteger(stepParam) && stepParam > 0 ? stepParam : null
  const tab: Tab = tabParam === 'steps' || (!tabParam && stepId) ? 'steps' : 'trace'
  const setTab = (t: Tab) => setSearch(t === 'trace' ? {} : { tab: t }, { replace: true })
  const openStep = (id: number) => {
    setSearch({ tab: 'steps', step: String(id) }, { replace: true })
    requestAnimationFrame(() => document.getElementById('explore')?.scrollIntoView({ behavior: 'smooth', block: 'start' }))
  }

  const header = (
    <PageHeader
      title="Run"
      crumbs={[
        { label: 'Runs', to: '/runs' },
        ...(p
          ? [{ label: repoShort(p.repo), to: `/repos/${p.repo_id}` }, { label: `#${p.number}` }]
          : [{ label: `#${params.number ?? ''}` }]),
      ]}
      actions={
        p ? (
          <>
            <LaneBadge className="hidden md:inline-flex" />
            {(p.forge_url || p.commit_url) && (
              <Button href={p.forge_url ?? p.commit_url} title={p.pr_number ? 'Open the pull request on GitHub' : 'Open the commit on GitHub'}>
                {p.pr_number ? `PR #${p.pr_number}` : 'Commit'}
                <ArrowUpRight className="h-3.5 w-3.5 text-subtle" aria-hidden />
              </Button>
            )}
            {p.woodpecker_url && (
              <Button href={p.woodpecker_url} title="Open this pipeline in Woodpecker">
                Woodpecker
                <ArrowUpRight className="h-3.5 w-3.5 text-subtle" aria-hidden />
              </Button>
            )}
          </>
        ) : undefined
      }
    />
  )

  if (isLoading) {
    return (
      <>
        {header}
        <PageBody className="space-y-5">
          <div className="flex items-center gap-4">
            <Skeleton className="h-12 w-12 rounded-[12px]" />
            <div className="flex-1 space-y-2">
              <Skeleton className="h-4 w-48" />
              <Skeleton className="h-7 w-3/4" />
            </div>
          </div>
          <Skeleton className="h-20 rounded-[10px]" />
          <Skeleton className="h-72 rounded-[10px]" />
        </PageBody>
      </>
    )
  }
  if (!data || data.problem || !p) {
    return (
      <>
        {header}
        <PageBody>
          <Panel>
            <UpstreamNotice upstream={data?.upstream} problem={data?.problem} onRetry={() => void refetch()} />
          </Panel>
        </PageBody>
      </>
    )
  }

  const failed = FAILED.has(p.status)
  return (
    <>
      {header}
      <PageBody className="page-in space-y-6">
        <StoryHeader p={p} ctx={ctx} now={now} />
        <Anatomy p={p} ctx={ctx} story={story} now={now} onStep={openStep} />
        {failed && <WhatFailed p={p} story={story} onStep={openStep} />}
        <div className="grid min-w-0 items-start gap-6 lg:grid-cols-2">
          <div className="min-w-0 space-y-6">
            <Phases story={story} p={p} />
          </div>
          <div className="min-w-0 space-y-6">
            <Shipped p={p} ctx={ctx} />
            <Insights story={story} ctx={ctx} p={p} />
          </div>
        </div>
        <section id="explore" className="min-w-0 scroll-mt-16">
          <div role="tablist" className="mb-3 flex gap-6 border-b border-border">
            <TabButton on={tab === 'trace'} onClick={() => setTab('trace')} icon={<Layers className="h-3.5 w-3.5" aria-hidden />}>
              Trace explorer
            </TabButton>
            <TabButton on={tab === 'steps'} onClick={() => setTab('steps')} icon={<ScrollText className="h-3.5 w-3.5" aria-hidden />}>
              Steps & logs
            </TabButton>
          </div>
          <Panel>
            {tab === 'trace' ? (
              <TraceView p={p} now={now} />
            ) : (
              <StepsView p={p} now={now} stepId={stepId} setStepId={openStep} />
            )}
          </Panel>
        </section>
      </PageBody>
    </>
  )
}

function TabButton({ on, onClick, children, icon }: { on: boolean; onClick: () => void; children: ReactNode; icon: ReactNode }) {
  return (
    <button
      type="button"
      role="tab"
      aria-selected={on}
      onClick={onClick}
      className={cn(
        'relative -mb-px inline-flex h-9 items-center gap-1.5 border-b-2 px-0.5 text-[13px] transition-colors',
        on ? 'border-fg font-medium text-fg' : 'border-transparent text-muted hover:text-fg',
      )}
    >
      {icon}
      {children}
    </button>
  )
}

// ----------------------------------------------------------------- header

const CLS_LABEL: Record<string, string> = { pr: 'PR checks', main: 'main-line runs', deploy: 'deploys' }

function StoryHeader({ p, ctx, now }: { p: PipelineDetail; ctx?: RunContextOut; now: number }) {
  const kind = kindOf(p)
  const running = p.status === 'running'
  const pending = p.status === 'pending' || p.status === 'blocked'
  const elapsed = running && p.started ? (now - Date.parse(p.started)) / 1000 : null
  const typical = ctx?.typical
  const failedStep = p.workflows.flatMap((w) => w.steps).find((s) => FAILED.has(s.state))
  const progress = liveProgress(elapsed, typical?.p50)
  return (
    <section className="min-w-0">
      <div className="flex min-w-0 items-start gap-4">
        <RepoGlyph repo={p.repo} size="xl" className="hidden sm:inline-flex" />
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1.5 text-[13px]">
            <RepoGlyph repo={p.repo} size="sm" className="sm:hidden" />
            <Link to={`/repos/${p.repo_id}`} className="font-medium text-fg hover:underline">
              {repoShort(p.repo)}
            </Link>
            <span className="tabular text-subtle">#{p.number}</span>
            <KindBadge kind={kind} long />
          </div>
          <h1 className="mt-1.5 text-[22px] leading-[1.25] font-semibold tracking-[-0.02em] text-balance break-words text-fg sm:text-[24px]">
            {p.message || `Pipeline #${p.number}`}
          </h1>
          <div className="mt-2.5 flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1.5 text-[13px]">
            <StatusBadge status={p.status} />
            {running ? (
              <span className="tabular text-fg-2">
                Running for <span className="font-semibold text-run-ink">{formatDuration(elapsed)}</span>
                {typical?.p50 != null && <span className="text-muted"> · usually {formatDuration(typical.p50)}</span>}
              </span>
            ) : pending ? (
              <span className="text-muted">{p.status === 'blocked' ? 'Waiting for approval' : 'Waiting for a free agent slot'}</span>
            ) : (
              <span className="tabular text-fg-2">
                {FAILED.has(p.status) ? 'Failed after ' : p.status === 'success' ? 'Passed in ' : 'Took '}
                <span className="font-semibold text-fg">{formatDuration(p.duration_s)}</span>
                {failedStep && (
                  <span className="text-muted">
                    {' '}
                    in <span className="text-fail-ink">{failedStep.name}</span>
                    {failedStep.exit_code ? ` (exit ${failedStep.exit_code})` : ''}
                  </span>
                )}
              </span>
            )}
            {!running && !pending && typical?.p50 != null && p.duration_s != null && (
              <span className={cn('text-[12.5px]', p.duration_s > (typical.p95 ?? Infinity) ? 'text-warn-ink' : 'text-muted')}>
                {vsTypical(p.duration_s, typical.p50)} for {CLS_LABEL[ctx?.cls ?? ''] ?? 'this repo'}
                <span className="text-subtle"> (n={typical.n})</span>
              </span>
            )}
            <span className="text-[12.5px] text-subtle" title={p.created ?? undefined}>
              {formatRelative(p.created, now)}
            </span>
          </div>
          {running && (
            <div className="mt-3 h-1.5 max-w-xl overflow-hidden rounded-full bg-track">
              <span
                className={cn('glide sheen relative block h-full rounded-full', progress != null && progress >= 0.97 ? 'bg-warn' : 'bg-run')}
                style={{ width: `${Math.round((progress ?? 0.3) * 100)}%` }}
              />
            </div>
          )}
        </div>
      </div>
      <Facts p={p} ctx={ctx} now={now} />
      {p.errors.length > 0 && (
        <div className="mt-4 rounded-[10px] border border-fail/30 bg-fail-soft px-4 py-3 text-[13px] text-fail-ink">
          {p.errors.map((e, i) => (
            <div key={i} className="break-words">
              {e}
            </div>
          ))}
        </div>
      )}
    </section>
  )
}

const CACHE_TEXT: Record<string, string> = {
  cold: 'Cold · deps installed from scratch',
  warm: 'Warm · dependency cache hit',
  cached: 'Fully cached · nothing re-ran',
  ran: 'Executed (no dep-cache verdict)',
}
const CI_SHORT: Record<string, string> = { cold: 'cold CI', warm: 'warm CI cache', cached: 'CI fully cached' }

function Facts({ p, ctx, now }: { p: PipelineDetail; ctx?: RunContextOut; now: number }) {
  const target = ctx?.readiness?.target
  return (
    <dl className="mt-5 grid grid-cols-1 gap-x-6 gap-y-3 rounded-[10px] border border-border bg-surface px-4 py-3.5 shadow-card sm:grid-cols-2 xl:grid-cols-4">
      <Fact label="Why it ran">
        <span className="flex min-w-0 items-start gap-1.5">
          {p.author_avatar && <img src={p.author_avatar} alt="" className="mt-0.5 h-4 w-4 shrink-0 rounded-full" referrerPolicy="no-referrer" />}
          <span className="line-clamp-2 min-w-0 whitespace-normal">{triggerText(p)}</span>
        </span>
      </Fact>
      <Fact label={p.pr_number ? 'Pull request' : 'Branch'}>
        {p.pr_number ? (
          <span className="inline-flex min-w-0 items-center gap-1.5">
            <ExtLink href={p.forge_url}>#{p.pr_number}</ExtLink>
            <span className="mono min-w-0 truncate text-[12px] text-muted" title={`${p.source_branch} → ${p.branch}`}>
              {p.source_branch} → {p.branch}
            </span>
          </span>
        ) : (
          <span className="mono text-[12px]">{p.branch ?? '-'}</span>
        )}
      </Fact>
      <Fact label="Commit">
        <span className="inline-flex min-w-0 items-center gap-2">
          <ExtLink href={p.commit_url} className="mono text-[12px]">
            {shortSha(p.commit)}
          </ExtLink>
          {ctx?.previous && (
            <Link
              to={`/pipelines/${ctx.previous.repo_id}/${ctx.previous.number}`}
              className="inline-flex min-w-0 items-center gap-1 truncate text-[12px] text-muted hover:text-fg"
              title="The previous run of this branch / PR"
            >
              <History className="h-3 w-3 shrink-0" aria-hidden />
              prev #{ctx.previous.number}
              <StatusIcon status={ctx.previous.status} className="h-3 w-3" quietOk />
              {formatDuration(ctx.previous.duration_s)}
            </Link>
          )}
        </span>
      </Fact>
      <Fact label={target ? 'Deploys to' : 'Cache'}>
        {target ? (
          <span className="inline-flex min-w-0 items-center gap-2">
            <TargetChip target={target} />
            {p.ci_state && CI_SHORT[p.ci_state] && <span className="truncate text-[12px] text-muted">{CI_SHORT[p.ci_state]}</span>}
          </span>
        ) : (
          <span className="truncate">{p.ci_state ? CACHE_TEXT[p.ci_state] : '-'}</span>
        )}
      </Fact>
      <span className="sr-only">{formatRelative(p.created, now)}</span>
    </dl>
  )
}

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="text-[12px] text-muted">{label}</dt>
      <dd className="mt-0.5 min-w-0 truncate text-[13px] text-fg">{children}</dd>
    </div>
  )
}

// ----------------------------------------------------------------- anatomy (where the time went)

function niceStep(totalS: number): number {
  const target = totalS / 5
  const steps = [1, 2, 5, 10, 15, 20, 30, 60, 120, 300, 600, 900, 1800, 3600]
  return steps.find((s) => s >= target) ?? 3600
}

function tick(s: number): string {
  if (s === 0) return '0'
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  const r = s % 60
  return r ? `${m}m${r}s` : `${m}m`
}

interface Row {
  step: Step
  wf: string
  a: number
  b: number
  trace?: Trace
  segments: Segment[]
  typical?: Typical
}

function Anatomy({
  p,
  ctx,
  story,
  now,
  onStep,
}: {
  p: PipelineDetail
  ctx?: RunContextOut
  story: StoryTraces
  now: number
  onStep: (id: number) => void
}) {
  const created = Date.parse(p.created ?? p.started ?? '')
  const started = p.started ? Date.parse(p.started) : NaN
  const live = isActive(p.status)
  const end = live ? now : p.finished ? Date.parse(p.finished) : now
  const typicalEnd = Number.isFinite(started) && ctx?.typical.p50 ? started + ctx.typical.p50 * 1000 : NaN

  const rows: Row[] = useMemo(() => {
    const out: Row[] = []
    for (const w of p.workflows)
      for (const s of w.steps) {
        if (!s.started) {
          out.push({ step: s, wf: w.name, a: NaN, b: NaN, segments: [], typical: ctx?.steps[`${w.name}/${s.name}`] })
          continue
        }
        const a = Date.parse(s.started)
        const b = s.state === 'running' ? now : s.finished ? Date.parse(s.finished) : a
        const trace = story.byStep.get(s.id)
        let segments: Segment[] = []
        if (trace) {
          const roots = buildTree(trace.spans, { showInternal: false })
          const t0 = Date.parse(trace.start)
          segments = phaseTimeline(roots).map((g) => ({ ...g, start: t0 + g.start, end: t0 + g.end }))
        }
        out.push({ step: s, wf: w.name, a, b, trace, segments, typical: ctx?.steps[`${w.name}/${s.name}`] })
      }
    return out
  }, [p.workflows, story.byStep, ctx?.steps, now])

  if (!Number.isFinite(created)) return null
  const domainEnd = Math.max(end, Number.isFinite(typicalEnd) ? typicalEnd : 0, ...rows.filter((r) => Number.isFinite(r.a) && r.typical?.p50).map((r) => r.a + (r.typical!.p50 ?? 0) * 1000))
  const total = Math.max(1, (domainEnd - created) / 1000)
  const stepS = niceStep(total)
  const ticks: number[] = []
  for (let t = 0; t <= total + 0.001; t += stepS) ticks.push(t)
  const x = (ms: number) => `${Math.max(0, Math.min(100, ((ms - created) / 1000 / total) * 100))}%`
  const w = (ms: number) => `${Math.max(0, Math.min(100, (ms / 1000 / total) * 100))}%`
  const crit = rows
    .filter((r) => Number.isFinite(r.b) && r.step.name !== 'clone' && r.step.type !== 'clone')
    .reduce<Row | null>((best, r) => (!best || r.b > best.b ? r : best), null)
  const phasesSeen = [...new Set(rows.flatMap((r) => r.segments.map((g) => g.phase)))]
  const queueMs = Number.isFinite(started) ? started - created : live ? now - created : 0

  let lastWf = ''
  return (
    <section aria-label="Where the time went" className="min-w-0 rounded-[12px] border border-border bg-surface shadow-card">
      <header className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 border-b border-border px-4 py-3">
        <div className="flex min-w-0 items-baseline gap-3">
          <h2 className="text-[13px] font-semibold text-fg">Where the time went</h2>
          <span className="text-[12px] text-muted">
            Woodpecker steps on one clock, split into Dagger phases
            {story.loading && <span className="text-subtle"> · reading traces…</span>}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-muted">
          {phasesSeen.length > 0 &&
            (['setup', 'install', 'test', 'build', 'publish', 'deploy'] as Phase[])
              .filter((ph) => phasesSeen.includes(ph))
              .map((ph) => (
                <span key={ph} className="inline-flex items-center gap-1.5">
                  <span className="h-2 w-2 rounded-[2px]" style={{ background: PHASE_VAR[ph] }} aria-hidden />
                  {PHASE_LABEL[ph]}
                </span>
              ))}
          <span className="inline-flex items-center gap-1.5">
            <span className="h-2 w-3 rounded-[2px] border border-dashed border-fg-2/60" aria-hidden />
            step p50
          </span>
        </div>
      </header>

      <div className={cn('relative px-4 pt-3', Number.isFinite(typicalEnd) ? 'pb-8' : 'pb-4')}>
        {/* axis */}
        <div className="grid grid-cols-[minmax(0,118px)_minmax(0,1fr)] gap-x-3 sm:grid-cols-[minmax(0,200px)_minmax(0,1fr)]">
          <div />
          <div className="relative mr-10 h-5 text-[10.5px] text-subtle sm:mr-14">
            {ticks.map((t, i) => (
              <span
                key={t}
                className={cn('tabular absolute top-0 -translate-x-1/2 whitespace-nowrap', i === 0 && 'translate-x-0', i % 2 === 1 && 'max-sm:hidden')}
                style={{ left: `${(t / total) * 100}%` }}
              >
                {tick(t)}
              </span>
            ))}
          </div>
        </div>

        <div className="relative">
          {/* grid + markers, behind the rows */}
          <div className="pointer-events-none absolute inset-0 grid grid-cols-[minmax(0,118px)_minmax(0,1fr)] gap-x-3 sm:grid-cols-[minmax(0,200px)_minmax(0,1fr)]" aria-hidden>
            <div />
            <div className="relative mr-10 sm:mr-14">
              {ticks.map((t) => (
                <span key={t} className="absolute inset-y-0 w-px bg-grid" style={{ left: `${(t / total) * 100}%` }} />
              ))}
              {Number.isFinite(typicalEnd) && (
                <span className="absolute top-0 -bottom-5 border-l border-dashed border-fg-2/50" style={{ left: x(typicalEnd) }}>
                  <span className="tabular absolute bottom-0 left-0 -translate-x-1/2 rounded-[3px] bg-surface px-1 text-[10.5px] whitespace-nowrap text-muted">
                    typical {formatDuration(ctx?.typical.p50)}
                  </span>
                </span>
              )}
              {live && <span className="absolute inset-y-0 w-px bg-run" style={{ left: x(now) }} />}
            </div>
          </div>

          {/* queue */}
          {queueMs > 500 && (
            <TimeRow label={<span className="text-muted">Queue</span>} right={formatDuration(queueMs / 1000)} rightCls="text-subtle">
              <span className="hatch absolute inset-y-[7px] rounded-[3px] bg-track" style={{ left: x(created), width: w(queueMs) }} />
            </TimeRow>
          )}

          {rows.map((r, i) => {
            const showWf = r.wf !== lastWf && p.workflows.length > 1
            lastWf = r.wf
            const failed = FAILED.has(r.step.state)
            const running = r.step.state === 'running'
            const dur = Number.isFinite(r.a) ? (r.b - r.a) / 1000 : null
            const slow = dur != null && r.typical?.p95 != null && r.typical.n >= 3 && dur > r.typical.p95
            const isCrit = crit?.step.id === r.step.id && !live
            return (
              <div key={r.step.id}>
                {showWf && (
                  <div className={cn('kicker pt-2 pb-1', i > 0 && 'mt-1 border-t border-border pt-3')}>{r.wf}</div>
                )}
                <TimeRow
                  onClick={() => onStep(r.step.id)}
                  title={`${r.wf} / ${r.step.name}, open log`}
                  label={
                    <span className="flex min-w-0 items-center gap-2">
                      <StatusIcon status={r.step.state} className="h-3.5 w-3.5" quietOk />
                      <span className={cn('min-w-0 truncate', isCrit ? 'font-medium text-fg' : 'text-fg-2')}>{r.step.name}</span>
                      {isCrit && (
                        <span className="hidden shrink-0 rounded-[4px] bg-selected px-1 text-[10px] font-medium text-muted sm:inline" title="This step decided when the run finished">
                          critical
                        </span>
                      )}
                    </span>
                  }
                  right={dur != null ? formatDuration(dur) : r.step.state === 'skipped' ? 'skipped' : '-'}
                  rightCls={cn(running ? 'text-run-ink' : slow ? 'text-warn-ink' : failed ? 'text-fail-ink' : 'text-fg-2')}
                  rightTitle={r.typical?.p50 != null ? `p50 ${formatDuration(r.typical.p50)} · p95 ${formatDuration(r.typical.p95)} (n=${r.typical.n})` : undefined}
                >
                  {Number.isFinite(r.a) && r.typical?.p50 != null && r.typical.n >= 2 && (
                    <span
                      className="absolute inset-y-[5px] rounded-[4px] border border-dashed border-fg-2/45"
                      style={{ left: x(r.a), width: w(r.typical.p50 * 1000) }}
                      aria-hidden
                    />
                  )}
                  {Number.isFinite(r.a) && (
                    <StepBar row={r} x={x} w={w} failed={failed} running={running} crit={isCrit} />
                  )}
                </TimeRow>
              </div>
            )
          })}
        </div>
      </div>
    </section>
  )
}

function TimeRow({
  label,
  right,
  rightCls,
  rightTitle,
  children,
  onClick,
  title,
}: {
  label: ReactNode
  right: ReactNode
  rightCls?: string
  rightTitle?: string
  children: ReactNode
  onClick?: () => void
  title?: string
}) {
  const inner = (
    <>
      <span className="flex min-w-0 items-center text-[12.5px]">{label}</span>
      <span className="relative mr-10 h-7 sm:mr-14">
        {children}
        <span className={cn('tabular absolute top-1/2 -right-10 w-9 -translate-y-1/2 text-right text-[11.5px] sm:-right-14 sm:w-12', rightCls)} title={rightTitle}>
          {right}
        </span>
      </span>
    </>
  )
  const cls = 'grid w-full grid-cols-[minmax(0,118px)_minmax(0,1fr)] items-center gap-x-3 rounded-md text-left sm:grid-cols-[minmax(0,200px)_minmax(0,1fr)]'
  return onClick ? (
    <button type="button" onClick={onClick} title={title} className={cn(cls, 'group -mx-1.5 w-[calc(100%+12px)] px-1.5 transition-colors hover:bg-hover')}>
      {inner}
    </button>
  ) : (
    <div className={cls}>{inner}</div>
  )
}

function StepBar({
  row,
  x,
  w,
  failed,
  running,
  crit,
}: {
  row: Row
  x: (ms: number) => string
  w: (ms: number) => string
  failed: boolean
  running: boolean
  crit: boolean
}) {
  const len = Math.max(0, row.b - row.a)
  const base = failed ? 'bg-fail' : running ? 'bg-run' : 'bg-bar/45'
  return (
    <span
      className={cn('glide absolute inset-y-[8px] overflow-hidden rounded-[3px]', base, running && 'sheen', crit && 'ring-1 ring-fg/35 ring-offset-1 ring-offset-surface')}
      style={{ left: x(row.a), width: w(len), minWidth: 3 }}
    >
      {!failed &&
        row.segments.map((g, i) => {
          const l = len > 0 ? ((g.start - row.a) / len) * 100 : 0
          const ww = len > 0 ? ((g.end - g.start) / len) * 100 : 0
          if (ww < 0.4) return null
          return (
            <span
              key={i}
              className="absolute inset-y-0"
              style={{ left: `${Math.max(0, l)}%`, width: `${Math.min(100 - Math.max(0, l), ww)}%`, background: PHASE_VAR[g.phase] }}
              title={`${PHASE_LABEL[g.phase]} · ${formatMs(g.end - g.start)}`}
            />
          )
        })}
    </span>
  )
}

// ----------------------------------------------------------------- phases

function usePhaseData(story: StoryTraces) {
  const key = story.traces.map((t) => `${t.trace_id}:${t.spans.length}`).join(',')
  return useMemo(() => {
    const perTrace = story.traces.map((t) => {
      const roots = buildTree(t.spans, { showInternal: false })
      return { trace: t, roots, stats: phaseStats(roots) }
    })
    const stats = mergeStats(perTrace.map((x) => x.stats))
    let slow: { label: string; ms: number; phase: Phase | null; trace: Trace } | null = null
    let pull: { label: string; ms: number; lookup: boolean } | null = null
    for (const x of perTrace) {
      const op = slowestOp(x.roots)
      if (op && (!slow || op.span.duration_ms > slow.ms)) slow = { label: opLabel(op.span), ms: op.span.duration_ms, phase: op.phase, trace: x.trace }
      for (const s of x.trace.spans) {
        if (s.name !== 'Container.from' || s.cached || (pull && s.duration_ms <= pull.ms)) continue
        const resolve = x.trace.spans
          .filter((c) => c.parent_id === s.span_id && c.name.startsWith('resolving '))
          .reduce((m, c) => Math.max(m, c.duration_ms), 0)
        pull = { label: opLabel(s).replace(/^pull /, ''), ms: s.duration_ms, lookup: resolve >= s.duration_ms * 0.8 }
      }
    }
    const crit = perTrace.reduce((n, x) => n + criticalPath(x.roots).size, 0)
    return { stats, slow, pull, perTrace, crit }
    // `key` stands for the traces' identity + completeness
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key])
}

function Phases({ story, p }: { story: StoryTraces; p: PipelineDetail }) {
  const { stats } = usePhaseData(story)
  const max = Math.max(1, ...stats.map((s) => s.ms))
  const ops = stats.reduce((n, s) => n + s.ops, 0)
  const cached = stats.reduce((n, s) => n + s.cached, 0)
  return (
    <Panel
      title={
        <span className="inline-flex items-center gap-2">
          <Gauge className="h-3.5 w-3.5 text-subtle" aria-hidden />
          Phases
        </span>
      }
      aside={ops ? <span className="tabular">{ops} ops · {cached} cached ({Math.round((cached / ops) * 100)}%)</span> : undefined}
    >
      {story.traces.length > 1 && stats.length > 0 && (
        <p className="border-b border-border px-4 py-2 text-[12px] text-muted">
          Time per phase, summed over {story.traces.length} Dagger calls that ran in parallel, it can exceed the run's wall clock.
        </p>
      )}
      {story.loading && !stats.length ? (
        <div className="space-y-3 p-4">
          {[0, 1, 2, 3].map((i) => (
            <Skeleton key={i} className="h-4" />
          ))}
        </div>
      ) : !stats.length ? (
        <p className="px-4 py-5 text-[13px] text-muted">
          {story.problem
            ? `Couldn't read the Dagger traces: ${story.problem}`
            : !p.commit
              ? 'No commit to correlate traces with.'
              : isActive(p.status)
                ? 'Phases appear as Dagger spans reach Tempo.'
                : 'No Dagger trace found for this run.'}
        </p>
      ) : (
        <ul className="divide-y divide-border">
          {stats.map((s) => (
            <PhaseRow key={s.phase} s={s} max={max} />
          ))}
        </ul>
      )}
      {p.ci_state && (
        <div className="border-t border-border px-4 py-2.5 text-[12px] text-muted">
          Dependency cache: <span className="text-fg-2">{CACHE_TEXT[p.ci_state]}</span>
        </div>
      )}
    </Panel>
  )
}

function PhaseRow({ s, max }: { s: PhaseStat; max: number }) {
  const cachedPct = s.ops ? s.cached / s.ops : 0
  return (
    <li className="grid grid-cols-[minmax(0,108px)_minmax(0,1fr)_56px] items-center gap-3 px-4 py-2.5 sm:grid-cols-[minmax(0,130px)_minmax(0,1fr)_64px]">
      <span className="flex min-w-0 items-center gap-2 text-[12.5px] text-fg-2">
        <span className="h-2.5 w-2.5 shrink-0 rounded-[3px]" style={{ background: PHASE_VAR[s.phase] }} aria-hidden />
        <span className="truncate">{PHASE_LABEL[s.phase]}</span>
      </span>
      <span className="min-w-0">
        <span className="block h-2 overflow-hidden rounded-full bg-track">
          <span className="block h-full rounded-full" style={{ width: `${Math.max(1.5, (s.ms / max) * 100)}%`, background: PHASE_VAR[s.phase] }} />
        </span>
        <span className="tabular mt-1 block text-[11px] text-subtle">
          {s.ops} op{s.ops === 1 ? '' : 's'}
          {s.cached > 0 && ` · ${Math.round(cachedPct * 100)}% cached`}
          {s.failed > 0 && <span className="text-fail-ink"> · {s.failed} failed</span>}
        </span>
      </span>
      <span className="tabular text-right text-[12.5px] font-medium text-fg">{formatMs(s.ms)}</span>
    </li>
  )
}

function Insights({ story, ctx, p }: { story: StoryTraces; ctx?: RunContextOut; p: PipelineDetail }) {
  const { slow, pull } = usePhaseData(story)
  const items: { icon: ReactNode; text: ReactNode }[] = []
  if (slow && slow.ms > 2000) {
    items.push({
      icon: <Zap className="h-3.5 w-3.5 text-subtle" aria-hidden />,
      text: (
        <>
          Slowest operation took <span className="font-medium text-fg">{formatMs(slow.ms)}</span>
          {slow.phase && <span className="text-muted"> ({PHASE_LABEL[slow.phase].toLowerCase()})</span>}:
          <code className="mono mt-1 block truncate rounded-[5px] bg-selected px-1.5 py-1 text-[11.5px] text-fg-2" title={slow.label}>
            {slow.label}
          </code>
        </>
      ),
    })
  }
  if (pull && pull.ms > 5000) {
    items.push({
      icon: <Layers className="h-3.5 w-3.5 text-subtle" aria-hidden />,
      text: (
        pull.lookup ? (
          <>
            Looking up the tag <span className="mono text-[12px] text-fg">{pull.label}</span> took{' '}
            <span className="font-medium text-fg">{formatMs(pull.ms)}</span>, a registry round-trip, not a download. Pinning the image by digest
            skips the lookup.
          </>
        ) : (
          <>
            Pulling <span className="mono text-[12px] text-fg">{pull.label}</span> took <span className="font-medium text-fg">{formatMs(pull.ms)}</span>.
          </>
        )
      ),
    })
  }
  if (p.queue_s != null && p.queue_s > 20) {
    items.push({
      icon: <History className="h-3.5 w-3.5 text-subtle" aria-hidden />,
      text: (
        <>
          Waited <span className="font-medium text-fg">{formatDuration(p.queue_s)}</span> for an agent slot before starting.
        </>
      ),
    })
  }
  if (p.ci_state === 'cold') {
    items.push({
      icon: <Layers className="h-3.5 w-3.5 text-subtle" aria-hidden />,
      text: <>Cold run: dependencies were installed from scratch. The next run of this lockfile will hit the dep cache.</>,
    })
  }
  if (ctx?.previous && ctx.previous.duration_s && p.duration_s) {
    const d = p.duration_s - ctx.previous.duration_s
    if (Math.abs(d) >= 5)
      items.push({
        icon: <History className="h-3.5 w-3.5 text-subtle" aria-hidden />,
        text: (
          <>
            {formatDuration(Math.abs(d))} {d > 0 ? 'slower' : 'faster'} than the previous run of this {p.pr_number ? 'PR' : 'branch'} (
            <Link className="underline-offset-2 hover:underline" to={`/pipelines/${ctx.previous.repo_id}/${ctx.previous.number}`}>
              #{ctx.previous.number}
            </Link>
            , {formatDuration(ctx.previous.duration_s)}).
          </>
        ),
      })
  }
  if (!items.length) return null
  return (
    <Panel title="Worth knowing">
      <ul className="divide-y divide-border">
        {items.map((it, i) => (
          <li key={i} className="flex min-w-0 gap-3 px-4 py-3 text-[13px] text-fg-2">
            <span className="mt-0.5 shrink-0">{it.icon}</span>
            <span className="min-w-0 flex-1">{it.text}</span>
          </li>
        ))}
      </ul>
    </Panel>
  )
}

// ----------------------------------------------------------------- what failed

function WhatFailed({ p, story, onStep }: { p: PipelineDetail; story: StoryTraces; onStep: (id: number) => void }) {
  const step = p.workflows.flatMap((w) => w.steps).find((s) => FAILED.has(s.state))
  const logs = useStepLogs(p.repo_id, p.number, step?.started ? step.id : null, false)
  const trace = step ? story.byStep.get(step.id) : undefined
  const errSpan = useMemo(() => {
    const spans = trace?.spans ?? story.traces.flatMap((t) => t.spans)
    return spans.filter((s) => s.status === 'error' && !s.internal).sort((a, b) => b.offset_ms - a.offset_ms)[0]
  }, [trace, story.traces])
  const lines = logs.data?.lines ?? []
  const errIdx = lines.map((l, i) => (l.type === 2 || /\b(error|FAIL|failed|Traceback|exit status)\b/i.test(l.text) ? i : -1)).filter((i) => i >= 0)
  const focus = errIdx.length ? errIdx[errIdx.length - 1] : lines.length - 1
  const tail = lines.slice(Math.max(0, focus - 9), focus + 3)
  return (
    <Panel
      className="border-fail/35"
      title={
        <span className="inline-flex items-center gap-2 text-fail-ink">
          <CircleX className="h-4 w-4" aria-hidden />
          What failed
        </span>
      }
      aside={
        step ? (
          <Button onClick={() => onStep(step.id)}>
            <ScrollText className="h-3.5 w-3.5" aria-hidden />
            Full log
          </Button>
        ) : undefined
      }
    >
      <div className="space-y-3 p-4">
        {step ? (
          <p className="text-[13px] text-fg-2">
            Step <span className="font-medium text-fg">{step.name}</span>
            {step.exit_code ? <> exited with code <span className="mono text-fail-ink">{step.exit_code}</span></> : ' failed'}
            {step.error ? <>, {step.error}</> : null}
            {step.duration_s != null && <span className="text-muted"> after {formatDuration(step.duration_s)}</span>}.
          </p>
        ) : (
          <p className="text-[13px] text-fg-2">{p.errors[0] ?? 'The pipeline failed before any step ran.'}</p>
        )}
        {errSpan && (
          <p className="text-[12.5px] text-muted">
            Dagger: <span className="mono text-fg-2">{errSpan.name}</span>
            {errSpan.status_message && <span className="text-fail-ink">, {errSpan.status_message}</span>}
          </p>
        )}
        {logs.isLoading && step?.started ? (
          <Skeleton className="h-40" />
        ) : tail.length ? (
          <pre className="scroll-quiet mono max-h-64 overflow-y-auto rounded-[8px] bg-log-bg px-3 py-2.5 text-[11.5px] leading-[1.6] whitespace-pre-wrap text-log-fg">
            {tail.map((l) => (
              <div key={l.line} className={cn(errIdx.includes(lines.indexOf(l)) && 'text-log-err')}>
                {l.text || ' '}
              </div>
            ))}
          </pre>
        ) : null}
      </div>
    </Panel>
  )
}

// ----------------------------------------------------------------- shipped

function Shipped({ p, ctx }: { p: PipelineDetail; ctx?: RunContextOut }) {
  const target = ctx?.readiness?.target
  const verdict = deployVerdict(p.deploy_outcome, p, target)
  const deployStep = p.workflows.flatMap((w) => w.steps).find((s) => /failsafe|deploy/i.test(s.name) && s.name !== 'clone')
  const r = ctx?.readiness
  const gha = ctx?.gha ?? []
  const shipped = p.deploy_outcome === 'deployed'
  return (
    <Panel
      className={cn(shipped && 'border-shipped/40')}
      title={
        <span className={cn('inline-flex items-center gap-2', shipped && 'text-shipped-ink')}>
          {(() => {
            const Icon = KIND[shipped ? 'deploy' : kindOf(p)].icon
            return <Icon className="h-3.5 w-3.5" aria-hidden />
          })()}
          Deploy
        </span>
      }
      aside={target ? <TargetChip target={target} /> : undefined}
    >
      <div className="space-y-3 p-4">
        <p className={cn('text-[14px] font-medium', verdict?.tone === 'shipped' ? 'text-shipped-ink' : verdict?.tone === 'fail' ? 'text-fail-ink' : 'text-fg')}>
          {verdict?.text ?? (isActive(p.status) ? 'Deploy step has not run yet' : 'No deploy step in this run')}
        </p>
        {deployStep?.duration_s != null && (
          <p className="tabular text-[12.5px] text-muted">
            Deploy step {formatDuration(deployStep.duration_s)}
            {shipped && ctx?.deploy_typical.p50 != null && <> · {vsTypical(p.deploy_s ?? deployStep.duration_s, ctx.deploy_typical.p50)} for this repo's deploys</>}
          </p>
        )}
        {r && (
          <p className="text-[12.5px] text-muted">
            Interlock <span className={r.interlock === 'armed' ? 'text-ok-ink' : 'text-warn-ink'}>{r.interlock}</span>
            {r.switch && (
              <>
                {' '}
                · switch <span className={r.switch === 'on' ? 'text-warn-ink' : 'text-fg-2'}>{r.switch}</span>
              </>
            )}
            {r.watched && r.deploy_workflows.length > 0 && <> · guards {r.deploy_workflows.join(', ')}</>}
          </p>
        )}
        {gha.length > 0 && (
          <div className="border-t border-border pt-3">
            <div className="kicker mb-2">GitHub Actions on this commit</div>
            <ul className="space-y-1.5">
              {gha.map((g) => (
                <li key={g.run_id} className="flex min-w-0 items-center gap-2 text-[12.5px]">
                  {g.conclusion === 'success' ? (
                    <CircleCheck className="h-3.5 w-3.5 shrink-0 text-ok" aria-hidden />
                  ) : (
                    <StatusIcon status={g.status === 'completed' ? (g.conclusion ?? 'unknown') : 'running'} className="h-3.5 w-3.5" />
                  )}
                  <ExtLink href={g.url} className="min-w-0 truncate">
                    {g.workflow}
                  </ExtLink>
                  <span className="text-subtle">{g.kind}</span>
                  <span className="tabular ml-auto text-muted">{formatDuration(g.duration_s)}</span>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </Panel>
  )
}

