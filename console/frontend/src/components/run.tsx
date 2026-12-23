/**
 * The run vocabulary every page shares: repo glyph, kind badge, run ribbon,
 * run row, live run, slot board, recent-runs strip. Learn it once, read every
 * page at a glance. Orange is reserved for "this reached production".
 */
import type { CSSProperties, ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { GitBranch, GitPullRequest } from 'lucide-react'

import type { LiveRun, Slots, StripRun } from '@/api/console'
import type { PipelineSummary, RunKind } from '@/api/types'
import { StatusIcon } from '@/components/status'
import { cn, formatDuration, formatRelative } from '@/lib/format'
import {
  KIND,
  kindOf,
  liveProgress,
  monogram,
  repoHue,
  repoShort,
  ribbonParts,
  targetLabel,
  vsTypical,
} from '@/lib/runs'

// ----------------------------------------------------------------- identity

const GLYPH_SIZE = {
  xs: 'h-4 w-4 rounded-[4px] text-[8px]',
  sm: 'h-5 w-5 rounded-[5px] text-[9.5px]',
  md: 'h-7 w-7 rounded-[7px] text-[11px]',
  lg: 'h-10 w-10 rounded-[10px] text-[15px]',
  xl: 'h-12 w-12 rounded-[12px] text-[18px]',
}

export function RepoGlyph({
  repo,
  size = 'sm',
  className,
}: {
  repo: string | null | undefined
  size?: keyof typeof GLYPH_SIZE
  className?: string
}) {
  return (
    <span
      className={cn('glyph inline-flex shrink-0 items-center justify-center font-semibold tracking-[-0.02em] select-none', GLYPH_SIZE[size], className)}
      style={{ '--h': repoHue(repo) } as CSSProperties}
      aria-hidden
    >
      {monogram(repo)}
    </span>
  )
}

export function RepoName({ repo, className, owner = false }: { repo: string; className?: string; owner?: boolean }) {
  const [o, n] = repo.includes('/') ? repo.split('/') : ['', repo]
  return (
    <span className={cn('min-w-0 truncate', className)} title={repo}>
      {owner && o && <span className="text-subtle">{o}/</span>}
      {n}
    </span>
  )
}

// ----------------------------------------------------------------- kind

const KIND_TONE = {
  shipped: 'bg-shipped-soft text-shipped-ink',
  alert: 'bg-warn-soft text-warn-ink',
  plain: 'bg-selected text-fg-2',
}

export function KindBadge({
  kind,
  className,
  long = false,
  bare = false,
}: {
  kind: RunKind
  className?: string
  long?: boolean
  /** Icon + text without the chip (dense rows). */
  bare?: boolean
}) {
  const k = KIND[kind]
  const Icon = k.icon
  return (
    <span
      className={cn(
        'inline-flex shrink-0 items-center gap-1 text-[11.5px] font-medium whitespace-nowrap',
        bare
          ? k.tone === 'shipped'
            ? 'text-shipped-ink'
            : k.tone === 'alert'
              ? 'text-warn-ink'
              : 'text-muted'
          : cn('h-[20px] rounded-[5px] pr-1.5 pl-1', KIND_TONE[k.tone]),
        className,
      )}
      title={k.long}
    >
      <Icon className="h-3 w-3 shrink-0" strokeWidth={2} aria-hidden />
      {long ? k.long : k.label}
    </span>
  )
}

export function TargetChip({ target, className }: { target?: string | null; className?: string }) {
  const label = targetLabel(target)
  if (!label) return null
  return (
    <span
      className={cn(
        'mono inline-flex h-[18px] shrink-0 items-center rounded-[4px] border border-border px-1.5 text-[10.5px] whitespace-nowrap text-muted',
        className,
      )}
      title="Roadrunner deploy target"
    >
      {label}
    </span>
  )
}

/** Branch or PR, as the forge names it. */
export function RefLabel({ run, className }: { run: PipelineSummary; className?: string }) {
  if (run.pr_number) {
    return (
      <span className={cn('inline-flex min-w-0 items-center gap-1', className)} title={`${run.source_branch ?? ''} → ${run.branch ?? ''}`}>
        <GitPullRequest className="h-3 w-3 shrink-0 text-subtle" aria-hidden />
        <span className="shrink-0">#{run.pr_number}</span>
        {run.source_branch && <span className="mono min-w-0 truncate text-[11px] text-subtle">{run.source_branch}</span>}
      </span>
    )
  }
  return (
    <span className={cn('inline-flex min-w-0 items-center gap-1', className)}>
      <GitBranch className="h-3 w-3 shrink-0 text-subtle" aria-hidden />
      <span className="mono min-w-0 truncate text-[11px]">{run.branch ?? '-'}</span>
    </span>
  )
}

// ----------------------------------------------------------------- ribbon

const PART_CLASS = {
  queue: 'hatch bg-track',
  ci: 'bg-bar',
  deploy: 'bg-shipped',
}

/**
 * The run ribbon: queue (hatched) → CI (ink) → deploy. The deploy segment is
 * orange only if the interlock actually deployed; a no-op deploy step is grey.
 * `scale` maps seconds to the full width (shared across a list), default = own total.
 */
export function RunRibbon({
  run,
  scale,
  className,
  height = 6,
}: {
  run: Pick<PipelineSummary, 'queue_s' | 'ci_s' | 'deploy_s' | 'duration_s' | 'deploy_outcome' | 'status'>
  scale?: number
  className?: string
  height?: number
}) {
  const parts = ribbonParts(run)
  const total = parts.reduce((a, p) => a + p.seconds, 0)
  const full = Math.max(scale ?? total, total, 1)
  const failed = ['failure', 'error', 'killed'].includes(run.status)
  const label = parts.map((p) => `${p.key} ${formatDuration(p.seconds)}`).join(', ')
  return (
    <span
      className={cn('flex min-w-0 overflow-hidden rounded-full bg-track', className)}
      style={{ height }}
      role="img"
      aria-label={label || 'no timing yet'}
      title={label}
    >
      {parts.map((p) => (
        <span
          key={p.key}
          className={cn(
            'h-full',
            p.key === 'deploy' && run.deploy_outcome !== 'deployed' ? 'bg-idle/60' : PART_CLASS[p.key],
            p.key === 'ci' && failed && 'bg-fail',
            p.key === 'deploy' && run.deploy_outcome === 'failed' && 'bg-fail',
          )}
          style={{ width: `${(p.seconds / full) * 100}%`, minWidth: p.seconds > 0 ? 2 : 0 }}
        />
      ))}
    </span>
  )
}

/** A running run's ribbon: elapsed time growing in the run colour (hatched while it waits). */
export function LiveRibbon({ elapsed, pending, scale, className }: { elapsed: number | null; pending: boolean; scale?: number; className?: string }) {
  const full = Math.max(scale ?? 0, (elapsed ?? 0) * 1.25, 1)
  return (
    <span className={cn('relative flex h-1.5 min-w-0 overflow-hidden rounded-full bg-track', className)} role="img" aria-label={pending ? 'waiting' : `running for ${formatDuration(elapsed)}`}>
      {pending ? (
        <span className="hatch absolute inset-0" />
      ) : (
        <span className="glide sheen relative h-full rounded-full bg-run" style={{ width: `${Math.min(100, ((elapsed ?? 0) / full) * 100)}%`, minWidth: 4 }} />
      )}
    </span>
  )
}

// ----------------------------------------------------------------- row

export function RunRow({
  run,
  now,
  scale,
  showRepo = true,
  compact = false,
  className,
  style,
}: {
  run: PipelineSummary
  now: number
  scale?: number
  showRepo?: boolean
  /** Message + meta + age only (narrow feeds). */
  compact?: boolean
  className?: string
  style?: CSSProperties
}) {
  const kind = kindOf(run)
  const live = ['running', 'pending', 'blocked'].includes(run.status)
  const elapsed = live && run.started ? (now - Date.parse(run.started)) / 1000 : null
  return (
    <Link
      to={`/pipelines/${run.repo_id}/${run.number}`}
      style={style}
      className={cn(
        'group grid min-w-0 grid-cols-[18px_minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1 px-4 py-2.5 transition-colors duration-100 hover:bg-hover',
        !compact && 'sm:grid-cols-[18px_minmax(0,1fr)_minmax(90px,160px)_64px_60px]',
        className,
      )}
    >
      <StatusIcon status={run.status} className="h-[15px] w-[15px]" />
      <span className="flex min-w-0 flex-col gap-0.5">
        <span className="flex min-w-0 items-center gap-2">
          {showRepo && <RepoGlyph repo={run.repo} size="xs" />}
          <span className="min-w-0 truncate text-[13px] text-fg group-hover:text-fg">{run.message || `Pipeline #${run.number}`}</span>
        </span>
        <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5 text-[11.5px] text-muted">
          <KindBadge kind={kind} bare />
          {showRepo && <span className="truncate text-fg-2">{repoShort(run.repo)}</span>}
          <span className="tabular text-subtle">#{run.number}</span>
          <RefLabel run={run} className="min-w-0 max-w-[16rem]" />
          {run.author && <span className="hidden truncate text-subtle md:inline">{run.author}</span>}
        </span>
      </span>
      {!compact && (
        <>
          <span className="hidden min-w-0 sm:block">
            {live ? <LiveRibbon elapsed={elapsed} pending={run.status !== 'running'} scale={scale} /> : <RunRibbon run={run} scale={scale} />}
          </span>
          <span className={cn('tabular hidden text-right text-[12px] sm:block', live ? 'text-run-ink' : 'text-fg-2')}>
            {formatDuration(live ? elapsed : run.duration_s)}
          </span>
        </>
      )}
      <span className="tabular text-right text-[11.5px] text-subtle" title={run.created ?? undefined}>
        {formatRelative(run.finished ?? run.created, now).replace(' ago', '')}
      </span>
    </Link>
  )
}

// ----------------------------------------------------------------- strip (recent runs)

/** The last runs of a repo as a strip of bars: height = duration, red = failed, orange cap = deployed. */
export function RecentStrip({ runs, className, height = 28 }: { runs: StripRun[]; className?: string; height?: number }) {
  const max = Math.max(1, ...runs.map((r) => r.duration_s ?? 0))
  const fails = runs.filter((r) => ['failure', 'error', 'killed'].includes(r.status)).length
  return (
    <div
      className={cn('flex items-end gap-[2px]', className)}
      style={{ height }}
      role="img"
      aria-label={`${runs.length} recent runs, ${fails} failed`}
    >
      {runs.map((r) => {
        const bad = ['failure', 'error', 'killed'].includes(r.status)
        const shipped = r.kind === 'deploy' || r.kind === 'first_deploy'
        const h = Math.max(3, Math.sqrt((r.duration_s ?? 0) / max) * height)
        return (
          <span
            key={r.number}
            className={cn('relative w-[5px] shrink-0 rounded-[1.5px]', bad ? 'bg-fail' : 'bg-bar/45')}
            style={{ height: h }}
            title={`#${r.number} ${r.status} · ${formatDuration(r.duration_s)}${shipped ? ' · deployed' : ''}`}
          >
            {shipped && <span className="absolute inset-x-0 top-0 h-[3px] rounded-[1.5px] bg-shipped" />}
          </span>
        )
      })}
      {!runs.length && <span className="text-[11.5px] text-subtle">No runs yet</span>}
    </div>
  )
}

// ----------------------------------------------------------------- live

export function LiveRunCard({ live, now, className, style }: { live: LiveRun; now: number; className?: string; style?: CSSProperties }) {
  const run = live.run
  const elapsed = run.started ? Math.max(0, (now - Date.parse(run.started)) / 1000) : null
  const pending = run.status !== 'running'
  const progress = liveProgress(elapsed, live.typical_s)
  const over = elapsed != null && live.typical_s != null && elapsed > live.typical_s
  return (
    <Link
      to={`/pipelines/${run.repo_id}/${run.number}`}
      style={style}
      className={cn(
        'group block min-w-0 rounded-[10px] border border-border bg-surface p-3.5 shadow-card transition-[border-color,box-shadow] duration-150 hover:border-border-strong',
        className,
      )}
    >
      <div className="flex min-w-0 items-start gap-3">
        <RepoGlyph repo={run.repo} size="md" />
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-center gap-2">
            <span className="truncate text-[13px] font-medium text-fg">{repoShort(run.repo)}</span>
            <span className="tabular text-[12px] text-subtle">#{run.number}</span>
            <KindBadge kind={kindOf(run)} className="ml-auto" />
          </div>
          <div className="mt-0.5 truncate text-[12.5px] text-fg-2">{run.message || '-'}</div>
        </div>
      </div>
      <div className="mt-3">
        <div className="relative h-1.5 overflow-hidden rounded-full bg-track">
          {pending ? (
            <span className="absolute inset-0 hatch opacity-70" />
          ) : (
            <span
              className={cn('glide sheen absolute inset-y-0 left-0 rounded-full', over ? 'bg-warn' : 'bg-run')}
              style={{ width: `${Math.round((progress ?? 0.35) * 100)}%` }}
            />
          )}
        </div>
        <div className="mt-2 flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-muted">
          <span className="inline-flex min-w-0 items-center gap-1.5">
            <span className={cn('h-1.5 w-1.5 shrink-0 rounded-full', pending ? 'bg-idle' : 'breathe bg-run')} aria-hidden />
            <span className="truncate">
              {pending
                ? run.status === 'blocked'
                  ? 'Needs approval'
                  : 'Waiting for an agent'
                : live.current_step
                  ? `${live.current_step}${live.steps_total ? ` · step ${Math.min(live.steps_done + 1, live.steps_total)} of ${live.steps_total}` : ''}`
                  : 'Starting'}
            </span>
          </span>
          <span className="tabular ml-auto text-fg-2">
            {formatDuration(pending ? (run.created ? (now - Date.parse(run.created)) / 1000 : null) : elapsed)}
            {!pending && live.typical_s != null && <span className="text-subtle"> / p50 {formatDuration(live.typical_s)}</span>}
          </span>
        </div>
      </div>
    </Link>
  )
}

/** Ten agent slots, filled by what's running now; pending runs queue to the right. */
export function SlotBoard({ slots, live, className }: { slots: Slots; live: LiveRun[]; className?: string }) {
  const running = live.filter((l) => l.run.status === 'running')
  const cells = Array.from({ length: slots.cap }, (_, i) => running[i] ?? null)
  const extraRunning = Math.max(0, slots.running - running.length)
  return (
    <div className={cn('min-w-0', className)}>
      <div
        className="grid gap-1.5 max-sm:!grid-cols-5"
        style={{ gridTemplateColumns: `repeat(${Math.min(10, Math.max(1, slots.cap))}, minmax(0, 1fr))` }}
        role="list"
        aria-label={`${slots.running} of ${slots.cap} slots busy`}
      >
        {cells.map((l, i) => (
          <div
            key={i}
            role="listitem"
            className={cn(
              'relative flex h-10 min-w-0 items-center justify-center overflow-hidden rounded-[7px] transition-[background-color,border-color] duration-300',
              l || i < running.length + extraRunning ? 'border border-run/30 bg-run-soft' : 'border border-dashed border-border-strong',
            )}
            title={l ? `${repoShort(l.run.repo)} #${l.run.number}` : i < running.length + extraRunning ? 'busy' : 'free slot'}
          >
            {l ? (
              <>
                <RepoGlyph repo={l.run.repo} size="sm" className="relative z-10" />
                <span
                  className="glide absolute inset-y-0 left-0 bg-run/15"
                  style={{ width: `${Math.round((liveProgress(l.elapsed_s, l.typical_s) ?? 0.4) * 100)}%` }}
                />
              </>
            ) : i < running.length + extraRunning ? (
              <span className="breathe h-1.5 w-1.5 rounded-full bg-run" />
            ) : null}
          </div>
        ))}
      </div>
    </div>
  )
}

export function Kicker({ children, className }: { children: ReactNode; className?: string }) {
  return <div className={cn('kicker', className)}>{children}</div>
}

/** "41s slower than p50" as plain secondary text; amber only beyond p95. */
export function VsTypical({
  seconds,
  p50,
  p95,
  className,
}: {
  seconds?: number | null
  p50?: number | null
  p95?: number | null
  className?: string
}) {
  const t = vsTypical(seconds, p50)
  if (!t) return null
  const slow = seconds != null && p95 != null && seconds > p95
  return <span className={cn('text-[12px]', slow ? 'text-warn-ink' : 'text-muted', className)}>{t}</span>
}

