import { useMemo, useState } from 'react'
import { useParams, useSearchParams } from 'react-router-dom'
import { ArrowUpRight, GitBranch, GitCommitHorizontal, GitPullRequest } from 'lucide-react'

import { isActive, usePipeline, useStepLogs, useTrace, useTraceLogs, useTraceSearch } from '@/api/hooks'
import type { PipelineDetail, Step, TraceSummary } from '@/api/types'
import { LogViewer } from '@/components/LogViewer'
import { StatusBadge, StatusIcon } from '@/components/status'
import { Button, Empty, ExtLink, PageBody, PageHeader, Panel, Skeleton, Time, UpstreamNotice } from '@/components/ui'
import { useNow } from '@/lib/useNow'
import { Waterfall } from '@/components/Waterfall'
import { addMinutes, cn, elapsedSince, formatAbsolute, formatDuration, formatMs, shortSha } from '@/lib/format'
import { SETTLE_MS } from '@/lib/runs'

type Tab = 'trace' | 'steps'


function repoName(full: string): string {
  return full.includes('/') ? full.split('/').slice(1).join('/') : full
}

function Bar({ p }: { p?: PipelineDetail | null }) {
  const params = useParams()
  return (
    <PageHeader
      title="Pipeline"
      crumbs={[
        { label: 'Pipelines', to: '/pipelines' },
        ...(p
          ? [
              { label: repoName(p.repo), to: `/pipelines/${p.repo_id}` },
              { label: `#${p.number}` },
            ]
          : [{ label: `#${params.number ?? ''}` }]),
      ]}
      actions={
        p ? (
          <>
            {p.commit_url && (
              <Button href={p.commit_url} title="Open the commit on GitHub">
                GitHub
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
}

function Fact({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="min-w-0">
      <div className="text-[12px] text-muted">{label}</div>
      <div className="mt-0.5 truncate text-[13px] text-fg">{children}</div>
    </div>
  )
}

function Header({ p, now }: { p: PipelineDetail; now: number }) {
  const live = p.status === 'running'
  const dur = live ? elapsedSince(p.started, now) : p.duration_s
  return (
    <div className="mb-5">
      <div className="flex min-w-0 flex-wrap items-start gap-x-3 gap-y-2">
        <StatusBadge status={p.status} className="mt-[3px] shrink-0" />
        <h1 className="min-w-0 flex-[1_1_16rem] text-[19px] leading-7 font-semibold tracking-[-0.015em] break-words text-fg">
          <span className="tabular font-normal text-subtle">#{p.number}</span> {p.message ?? '(no message)'}
        </h1>
      </div>
      <div className="mt-4 grid grid-cols-2 gap-x-6 gap-y-3 rounded-[10px] border border-border bg-surface px-4 py-3 shadow-card sm:grid-cols-3 lg:grid-cols-[repeat(5,minmax(0,auto))_1fr]">
        <Fact label={live ? 'Running for' : 'Duration'}>
          <span className={cn('tabular text-[15px] font-semibold', live ? 'text-run-ink' : 'text-fg')}>
            {p.status === 'pending' ? '-' : formatDuration(dur)}
          </span>
        </Fact>
        <Fact label={p.pr_number != null ? 'Pull request' : 'Branch'}>
          <span className="inline-flex min-w-0 items-center gap-1.5">
            {p.pr_number != null ? (
              <>
                <GitPullRequest className="h-3.5 w-3.5 shrink-0 text-subtle" aria-hidden />
                <ExtLink href={p.forge_url} title="Open pull request on GitHub">
                  #{p.pr_number}
                </ExtLink>
                {p.source_branch && (
                  <span className="min-w-0 truncate text-muted" title={`${p.source_branch} → ${p.branch ?? ''}`}>
                    {p.source_branch} → {p.branch ?? '-'}
                  </span>
                )}
              </>
            ) : (
              <>
                <GitBranch className="h-3.5 w-3.5 shrink-0 text-subtle" aria-hidden />
                <span className="truncate">{p.branch ?? '-'}</span>
              </>
            )}
          </span>
        </Fact>
        <Fact label="Commit">
          <span className="inline-flex items-center gap-1.5">
            <GitCommitHorizontal className="h-3.5 w-3.5 shrink-0 text-subtle" aria-hidden />
            <ExtLink href={p.commit_url} className="mono text-[12px]" title="Open commit on GitHub">
              {shortSha(p.commit)}
            </ExtLink>
          </span>
        </Fact>
        <Fact label="Triggered by">
          <span className="inline-flex min-w-0 items-center gap-1.5">
            {p.author_avatar && (
              <img src={p.author_avatar} alt="" className="h-4 w-4 shrink-0 rounded-full" referrerPolicy="no-referrer" />
            )}
            <span className="truncate">{p.author ?? '-'}</span>
            {p.event && <span className="shrink-0 text-muted">· {p.event.replace('_', ' ')}</span>}
          </span>
        </Fact>
        <Fact label="Created">
          <span title={formatAbsolute(p.created)}>
            <Time iso={p.created} now={now} />
          </span>
        </Fact>
      </div>
      {p.errors.length > 0 && (
        <div className="mt-4 rounded-[10px] border border-fail/30 bg-fail-soft px-4 py-3 text-[13px] text-fail-ink">
          {p.errors.map((e, i) => (
            <div key={i} className="break-words">
              {e}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

function Tabs({
  tab,
  setTab,
  traceCount,
  stepCount,
}: {
  tab: Tab
  setTab: (t: Tab) => void
  traceCount: number | null
  stepCount: number
}) {
  const item = (key: Tab, label: string, count: number | null) => (
    <button
      type="button"
      role="tab"
      aria-selected={tab === key}
      onClick={() => setTab(key)}
      className={cn(
        'relative -mb-px inline-flex h-9 items-center gap-2 border-b-2 px-0.5 text-[13px] transition-colors',
        tab === key ? 'border-brand font-medium text-fg' : 'border-transparent text-muted hover:text-fg',
      )}
    >
      {label}
      {count != null && (
        <span className="tabular rounded-full bg-selected px-1.5 text-[11px] leading-[18px] font-medium text-muted">
          {count}
        </span>
      )}
    </button>
  )
  return (
    <div role="tablist" className="mb-4 flex gap-6 border-b border-border">
      {item('trace', 'Dagger trace', traceCount)}
      {item('steps', 'Steps & logs', stepCount)}
    </div>
  )
}

/** Spans keep arriving for a little while after a run ends (the exporter
 * batches, and the root span is sent last), so keep polling briefly. */

export function TraceView({ p, now }: { p: PipelineDetail; now: number }) {
  const finishedAt = p.finished ? Date.parse(p.finished) : NaN
  const running = isActive(p.status)
  const live = running || (Number.isFinite(finishedAt) && now - finishedAt < SETTLE_MS)
  const search = useTraceSearch(
    {
      sha: p.commit,
      repo: p.repo,
      pipeline: p.number,
      since: addMinutes(p.created ?? p.started, -15),
      until: isActive(p.status) ? null : addMinutes(p.finished ?? p.started ?? p.created, 20),
      live,
    },
    !!p.commit,
  )
  const traces = search.data?.traces ?? []
  const [chosen, setChosen] = useState<string | null>(null)
  // Default to the call that took longest: it decided when the run ended.
  const longest = traces.reduce<TraceSummary | undefined>((m, t) => (!m || (t.duration_ms ?? 0) > (m.duration_ms ?? 0) ? t : m), undefined)
  const current: TraceSummary | undefined = traces.find((t) => t.trace_id === chosen) ?? longest
  const traceQ = useTrace(current?.trace_id ?? null, live)
  const trace = traceQ.data?.trace ?? null
  const logsQ = useTraceLogs(trace?.trace_id ?? null, trace?.start ?? null, trace?.duration_ms ?? 0, live)

  if (!p.commit) return <Empty>This pipeline has no commit to correlate traces with.</Empty>
  if (search.isLoading) return <Skeleton className="m-5 h-72" />
  if (search.data?.problem) {
    return <UpstreamNotice upstream={search.data.upstream} problem={search.data.problem} onRetry={() => void search.refetch()} />
  }
  if (!traces.length) {
    return (
      <Empty>
        {live
          ? 'Waiting for Dagger spans… they reach Tempo as each operation finishes.'
          : 'No Dagger trace found for this pipeline. Steps that run Dagger export spans tagged with git.sha and woodpecker.pipeline; check the step logs.'}
        {search.data?.query && (
          <div className="mono mx-auto mt-3 max-w-[60ch] rounded-md bg-selected px-2 py-1 text-[11px] break-all text-muted">{search.data.query}</div>
        )}
      </Empty>
    )
  }
  return (
    <div>
      {traces.length > 1 && (
        <div className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-2.5">
          <span className="mr-1 text-[12px] text-muted">Dagger calls</span>
          {traces.map((t) => (
            <Button key={t.trace_id} active={t.trace_id === current?.trace_id} onClick={() => setChosen(t.trace_id)}>
              <span className="max-w-[280px] truncate" title={t.root_name ?? undefined}>
                {traceLabel(t)}
              </span>
              <span className="tabular text-subtle">{formatMs(t.duration_ms)}</span>
            </Button>
          ))}
        </div>
      )}
      {traceQ.data?.problem ? (
        <UpstreamNotice upstream={traceQ.data.upstream} problem={traceQ.data.problem} onRetry={() => void traceQ.refetch()} />
      ) : !trace ? (
        <Skeleton className="m-5 h-72" />
      ) : (
        <Waterfall
          key={trace.trace_id}
          trace={trace}
          logs={logsQ.data?.logs ?? []}
          logsLoading={logsQ.isLoading}
          logsProblem={logsQ.data?.problem?.detail ?? (logsQ.error ? String(logsQ.error) : null)}
          live={running}
        />
      )}
    </div>
  )
}

/** `ci --src=. --repo=…` → `ci`: the Dagger function a trace ran. */
function traceLabel(t: TraceSummary): string {
  const fn = t.root_name?.trim().split(/\s+/)[0]
  return fn || t.service || t.trace_id.slice(0, 8)
}

/** The step worth reading first: what failed, what's running, else where the time went. */
function defaultStep(p: PipelineDetail): Step | null {
  const steps = p.workflows.flatMap((w) => w.steps)
  return (
    steps.find((s) => s.state === 'failure' || s.state === 'error') ??
    steps.find((s) => s.state === 'running') ??
    [...steps].filter((s) => s.started).sort((a, b) => (b.duration_s ?? 0) - (a.duration_s ?? 0))[0] ??
    steps[0] ??
    null
  )
}

export function StepsView({
  p,
  now,
  stepId,
  setStepId,
}: {
  p: PipelineDetail
  now: number
  stepId: number | null
  setStepId: (id: number) => void
}) {
  const all = useMemo(() => p.workflows.flatMap((w) => w.steps), [p.workflows])
  const step = all.find((s) => s.id === stepId) ?? defaultStep(p)
  const stepLive = step?.state === 'running'
  const stepFailed = step?.state === 'failure' || step?.state === 'error'
  const logs = useStepLogs(p.repo_id, p.number, step?.started ? step.id : null, stepLive)

  if (!p.workflows.length) return <Empty>No workflows yet.</Empty>
  // Each step's slice of the pipeline's wall-clock window, for the mini Gantt.
  const t0 = Date.parse(p.started ?? p.created ?? '')
  const t1 = p.status === 'running' ? now : Date.parse(p.finished ?? '')
  const span = Number.isFinite(t0) && Number.isFinite(t1) && t1 > t0 ? t1 - t0 : 0
  const slice = (st: Step) => {
    if (!span || !st.started) return null
    const a = Date.parse(st.started)
    const b = st.state === 'running' ? now : st.finished ? Date.parse(st.finished) : a
    const l = Math.max(0, Math.min(1, (a - t0) / span))
    const r = Math.max(l, Math.min(1, (b - t0) / span))
    return { left: l * 100, width: Math.max((r - l) * 100, 1.5) }
  }
  return (
    <div className="grid min-w-0 lg:grid-cols-[300px_minmax(0,1fr)]">
      <div className="border-b border-border bg-surface-2 lg:border-r lg:border-b-0">
        {p.workflows.map((w) => (
          <div key={w.id} className="border-b border-border last:border-0">
            <div className="flex h-10 items-center justify-between gap-2 px-4">
              <span className="inline-flex min-w-0 items-center gap-2 text-[12px] font-medium text-muted">
                <StatusIcon status={w.state} className="h-3.5 w-3.5" />
                <span className="truncate">{w.name}</span>
              </span>
              <span className="tabular text-[12px] text-subtle">
                {w.state === 'running' ? formatDuration(elapsedSince(w.started, now)) : formatDuration(w.duration_s)}
              </span>
            </div>
            <ul className="px-1.5 pb-2">
              {w.steps.map((s) => {
                const sel = step?.id === s.id
                const sl = slice(s)
                return (
                  <li key={s.id}>
                    <button
                      type="button"
                      onClick={() => setStepId(s.id)}
                      aria-current={sel ? 'true' : undefined}
                      className={cn(
                        'w-full rounded-md px-2.5 pt-1.5 pb-2 text-left text-[13px] transition-colors',
                        sel ? 'bg-selected font-medium text-fg' : 'text-fg-2 hover:bg-hover hover:text-fg',
                      )}
                    >
                      <span className="flex items-center gap-2">
                        <StatusIcon status={s.state} className="h-3.5 w-3.5" />
                        <span className="min-w-0 flex-1 truncate">{s.name}</span>
                        <span className="tabular text-[12px] font-normal text-muted">
                          {s.state === 'running'
                            ? formatDuration(elapsedSince(s.started, now))
                            : s.started
                              ? formatDuration(s.duration_s)
                              : ''}
                        </span>
                      </span>
                      <span className="relative mt-1.5 ml-[22px] block h-[3px] rounded-full bg-track" aria-hidden>
                        {sl && (
                          <span
                            className={cn(
                              'absolute inset-y-0 rounded-full',
                              s.state === 'running'
                                ? 'bg-run'
                                : s.state === 'failure' || s.state === 'error'
                                  ? 'bg-fail'
                                  : sel
                                    ? 'bg-bar-strong'
                                    : 'bg-bar',
                            )}
                            style={{ left: `${sl.left}%`, width: `${sl.width}%` }}
                          />
                        )}
                      </span>
                    </button>
                  </li>
                )
              })}
            </ul>
          </div>
        ))}
      </div>
      <div className="min-w-0 p-4">
        {step ? (
          <>
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div className="flex min-w-0 items-center gap-2.5">
                <StatusBadge status={step.state} />
                <span className="truncate text-[14px] font-semibold text-fg">{step.name}</span>
              </div>
              <div className="text-[12px] text-muted">
                {step.exit_code ? `exit code ${step.exit_code} · ` : ''}
                {step.error ? `${step.error} · ` : ''}
                {step.started ? (
                  <>
                    started <Time iso={step.started} now={now} />
                  </>
                ) : (
                  'not started'
                )}
              </div>
            </div>
            {logs.data?.problem ? (
              <UpstreamNotice problem={logs.data.problem} onRetry={() => void logs.refetch()} compact />
            ) : (
              <LogViewer
                live={stepLive}
                emptyText={!step.started ? 'Step has not started yet.' : logs.isLoading ? 'Loading logs…' : 'No output.'}
                lines={(logs.data?.lines ?? []).map((l) => ({
                  key: l.line,
                  text: l.text,
                  prefix: l.time != null ? `${l.time}s` : undefined,
                  // A passing step's log mentioning "error" is not an error.
                  error: stepFailed && (l.type === 2 || /\b(error|FAIL)\b/.test(l.text)),
                }))}
                footer={logs.data?.truncated ? 'Showing the last 20,000 lines.' : undefined}
              />
            )}
          </>
        ) : (
          <Empty>Select a step.</Empty>
        )}
      </div>
    </div>
  )
}

export function PipelineDetailPage() {
  const params = useParams()
  const repoId = Number(params.repoId)
  const number = Number(params.number)
  const { data, isLoading, refetch } = usePipeline(repoId, number)
  const now = useNow(1_000)
  // Tab and step live in the URL so a link can point at a step's log.
  const [search, setSearch] = useSearchParams()
  const tabParam = search.get('tab')
  const tab: Tab | null = tabParam === 'steps' || tabParam === 'trace' ? tabParam : null
  const stepParam = Number(search.get('step'))
  const stepId = Number.isInteger(stepParam) && stepParam > 0 ? stepParam : null
  const setTab = (t: Tab) => setSearch(t === 'trace' ? {} : { tab: t }, { replace: true })
  const setStepId = (id: number) => setSearch({ tab: 'steps', step: String(id) }, { replace: true })

  if (isLoading) {
    return (
      <>
        <Bar />
        <PageBody className="space-y-4">
          <Skeleton className="h-7 w-2/3" />
          <Skeleton className="h-16" />
          <Skeleton className="h-96" />
        </PageBody>
      </>
    )
  }
  if (!data || data.problem || !data.pipeline) {
    return (
      <>
        <Bar />
        <PageBody>
          <Panel>
            <UpstreamNotice upstream={data?.upstream} problem={data?.problem} onRetry={() => void refetch()} />
          </Panel>
        </PageBody>
      </>
    )
  }
  const p = data.pipeline
  const stepCount = p.workflows.reduce((n, w) => n + w.steps.length, 0)
  const current: Tab = tab ?? (stepId ? 'steps' : 'trace')
  return (
    <>
      <Bar p={p} />
      <PageBody>
        <Header p={p} now={now} />
        <Tabs tab={current} setTab={setTab} traceCount={null} stepCount={stepCount} />
        <Panel>
          {current === 'trace' ? (
            <TraceView p={p} now={now} />
          ) : (
            <StepsView p={p} now={now} stepId={stepId} setStepId={setStepId} />
          )}
        </Panel>
      </PageBody>
    </>
  )
}
