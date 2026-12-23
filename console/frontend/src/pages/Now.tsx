/**
 * Now, the fleet at a glance: who is in control, what is running (live),
 * what needs a person, how each repo is doing, and what just happened.
 */
import { useMemo, useState, type CSSProperties, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { ArrowRight, Check, CheckCheck, CircleAlert, Info, ShieldCheck, TriangleAlert, Undo2 } from 'lucide-react'

import { useFleetNow, type Attention, type NowOut, type PulsePoint, type RepoTile } from '@/api/console'
import { useEngines, type EngineHost, type EnginesOut, type EngineToday } from '@/api/engines'
import { useOutage } from '@/api/hooks'
import {
  Kicker,
  LiveRunCard,
  RecentStrip,
  RepoGlyph,
  RunRow,
  SlotBoard,
  TargetChip,
} from '@/components/run'
import { PageBody, PageHeader, Skeleton } from '@/components/ui'
import { cn, formatDuration, formatPercent, formatRelative } from '@/lib/format'
import { repoShort } from '@/lib/runs'
import { oomBadge } from '@/lib/oom'
import { useReadMarks, type ReadMarks } from '@/lib/readMarks'
import { formatBytes } from '@/lib/scales'
import { describeStatus, TONES } from '@/lib/status'
import { useNow } from '@/lib/useNow'

const NO_ITEMS: Attention[] = []

export function NowPage() {
  const q = useFleetNow()
  const now = useNow(1000)
  const d = q.data
  const failing = d?.failing ?? NO_ITEMS
  const failingKeys = useMemo(() => failing.map((a) => a.key), [failing])
  const marks = useReadMarks(failingKeys)
  return (
    <>
      <PageHeader title="Now" subtitle="The CI/CD fleet, live" actions={<LaneBadge />} />
      <PageBody className="page-in space-y-6">
        {!d ? (
          <NowSkeleton />
        ) : (
          <>
            <Hero d={d} now={now} read={marks.read} />
            {d.attention.length > 0 && <AttentionList items={d.attention} now={now} />}
            <Running d={d} now={now} />
            <Engines />
            <FailingBuilds items={failing} marks={marks} now={now} />
            <div className="grid min-w-0 gap-6 2xl:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)]">
              <Repos tiles={d.repos} now={now} />
              <Activity d={d} now={now} />
            </div>
            <Footnotes d={d} now={now} />
          </>
        )}
      </PageBody>
    </>
  )
}

// ----------------------------------------------------------------- lane

export function LaneBadge({ className }: { className?: string }) {
  const o = useOutage().data
  if (!o?.configured) return null
  const failsafe = o.lane === 'woodpecker'
  return (
    <Link
      to="/outage"
      className={cn(
        'inline-flex h-7 items-center gap-2 rounded-full border pr-3 pl-2 text-[12px] font-medium transition-colors',
        failsafe
          ? 'border-warn/40 bg-warn-soft text-warn-ink hover:border-warn/70'
          : 'border-border bg-surface text-fg-2 shadow-card hover:border-border-strong',
        className,
      )}
      title={failsafe ? 'Deploys run on Roadrunner' : 'GitHub Actions deploys; Roadrunner is armed'}
    >
      <span className={cn('h-2 w-2 rounded-full', failsafe ? 'breathe bg-warn' : 'bg-ok')} aria-hidden />
      {failsafe ? 'Roadrunner in control' : 'GitHub Actions in control'}
    </Link>
  )
}

// ----------------------------------------------------------------- hero

/** Only the CI system can make the headline red; a repo's failing build is news, not an alarm. */
function headline(d: NowOut, read: ReadonlySet<string>): { text: string; tone: 'calm' | 'busy' | 'trouble' } {
  const sys = d.attention.length
  const crit = d.attention.some((a) => a.severity === 'critical')
  const running = d.slots.running
  const pending = d.slots.pending + d.slots.waiting_on_deps
  if (sys) return { text: `${sys} thing${sys > 1 ? 's' : ''} need${sys > 1 ? '' : 's'} attention`, tone: crit ? 'trouble' : 'busy' }
  if (running || pending) {
    const parts = [running && `${running} running`, pending && `${pending} queued`].filter(Boolean)
    return { text: parts.join(' · '), tone: 'busy' }
  }
  const unread = (d.failing ?? []).filter((a) => !read.has(a.key))
  const red = unread.filter((a) => a.key.startsWith('red:')).length
  const approvals = unread.length - red
  if (red) return { text: `${red} repo${red > 1 ? 's' : ''} red on main`, tone: 'calm' }
  if (approvals) return { text: `${approvals} pipeline${approvals > 1 ? 's' : ''} awaiting approval`, tone: 'calm' }
  return { text: 'All quiet', tone: 'calm' }
}

function Hero({ d, now, read }: { d: NowOut; now: number; read: ReadonlySet<string> }) {
  const h = headline(d, read)
  const healthy = d.repos.filter((r) => r.health.state === 'healthy').length
  const last = d.activity[0]
  return (
    <section className="grid min-w-0 gap-5 rounded-[12px] border border-border bg-surface p-5 shadow-card lg:grid-cols-[minmax(0,1fr)_minmax(0,1.1fr)] lg:gap-8 lg:p-6">
      <div className="flex min-w-0 flex-col justify-between gap-5">
        <div className="min-w-0">
          <Kicker>Fleet · {new Date(now).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</Kicker>
          <h2
            className={cn(
              'mt-2 text-[28px] leading-[1.1] font-semibold tracking-[-0.025em] text-balance sm:text-[32px]',
              h.tone === 'trouble' ? 'text-fail-ink' : 'text-fg',
            )}
          >
            {h.text}
          </h2>
          <p className="mt-2 text-[13px] text-pretty text-muted">
            {healthy} of {d.repos.length} repositories healthy on Roadrunner
            {last ? (
              <>
                {' '}
                · last run finished <span className="text-fg-2">{formatRelative(last.finished ?? last.created, now)}</span>
              </>
            ) : null}
          </p>
        </div>
        <dl className="grid grid-cols-2 gap-x-6 gap-y-4 sm:grid-cols-4">
          <Figure label="Runs · 24h" value={d.today.runs ?? 0} />
          <Figure
            label="Failed"
            value={d.today.failed ?? 0}
            tone={d.today.failed ? 'text-fail-ink' : undefined}
            hint={d.today.runs ? formatPercent((d.today.failed ?? 0) / d.today.runs) : undefined}
          />
          <Figure label="Deployed" value={d.today.deploys ?? 0} mark="shipped" hint="Roadrunner" />
          <Figure label="Fully cached" value={d.today.cached ?? 0} hint={d.today.runs ? formatPercent((d.today.cached ?? 0) / d.today.runs) : undefined} />
        </dl>
      </div>
      <div className="min-w-0">
        <div className="mb-2.5 flex items-baseline justify-between gap-3">
          <Kicker>Agent slots</Kicker>
          <span className="tabular text-[12px] text-muted">
            <span className="text-fg">{d.slots.running}</span> / {d.slots.cap} busy
            {d.slots.pending + d.slots.waiting_on_deps > 0 && (
              <span className="text-warn-ink"> · {d.slots.pending + d.slots.waiting_on_deps} waiting</span>
            )}
          </span>
        </div>
        <SlotBoard slots={d.slots} live={d.live} />
        <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-muted">
          <span>
            Agents{' '}
            <span className={cn('tabular', d.slots.agents_total && (d.slots.agents_online ?? 0) < d.slots.agents_total ? 'text-fail-ink' : 'text-fg-2')}>
              {d.slots.agents_online ?? '-'} / {d.slots.agents_total ?? '-'}
            </span>{' '}
            online
          </span>
          {d.slots.paused && <span className="text-warn-ink">Queue paused</span>}
        </div>
        {d.pulse.length > 0 && <Pulse points={d.pulse} />}
      </div>
    </section>
  )
}

/** Runs started per hour, last 24 h: the fleet's rhythm. Red = failed, orange tick = deployed. */
function Pulse({ points }: { points: PulsePoint[] }) {
  const max = Math.max(1, ...points.map((p) => p.runs))
  const total = points.reduce((a, p) => a + p.runs, 0)
  const H = 44
  return (
    <div className="mt-5 min-w-0">
      <div className="mb-2 flex items-baseline justify-between gap-3">
        <Kicker>Last 24 hours</Kicker>
        <span className="tabular text-[11.5px] text-subtle">peak {max}/h</span>
      </div>
      <div className="flex items-end gap-[3px]" style={{ height: H }} role="img" aria-label={`${total} runs in the last 24 hours, peak ${max} per hour`}>
        {points.map((p, i) => {
          const h = p.runs ? Math.max(3, (p.runs / max) * H) : 2
          const fh = p.runs ? (p.failed / p.runs) * h : 0
          const label = new Date(p.t).toLocaleTimeString([], { hour: 'numeric' })
          return (
            <span
              key={p.t}
              className={cn('relative flex min-w-0 flex-1 flex-col justify-end overflow-hidden rounded-[2px]', p.runs ? 'bg-bar/40' : 'bg-track')}
              style={{ height: h, animationDelay: `${i * 12}ms` }}
              title={`${label}: ${p.runs} runs${p.failed ? `, ${p.failed} failed` : ''}${p.deployed ? `, ${p.deployed} deployed` : ''}`}
            >
              {p.deployed > 0 && <span className="absolute inset-x-0 top-0 h-[3px] bg-shipped" />}
              {fh > 0 && <span className="w-full bg-fail" style={{ height: Math.max(2, fh) }} />}
            </span>
          )
        })}
      </div>
      <div className="tabular mt-1 flex justify-between text-[10.5px] text-subtle">
        <span>{new Date(points[0].t).toLocaleTimeString([], { hour: 'numeric' })}</span>
        <span>now</span>
      </div>
    </div>
  )
}

function Figure({
  label,
  value,
  tone,
  hint,
  mark,
}: {
  label: string
  value: ReactNode
  tone?: string
  hint?: ReactNode
  mark?: 'shipped'
}) {
  return (
    <div className="min-w-0">
      <dt className="flex items-center gap-1.5 text-[12px] whitespace-nowrap text-muted">
        {mark === 'shipped' && <span className="h-1.5 w-1.5 rounded-full bg-shipped" aria-hidden />}
        {label}
      </dt>
      <dd className={cn('tabular mt-0.5 text-[22px] leading-7 font-semibold tracking-[-0.02em]', tone ?? 'text-fg')}>
        {value}
        {hint && <span className="ml-1.5 text-[12px] font-normal tracking-normal text-subtle">{hint}</span>}
      </dd>
    </div>
  )
}

// ----------------------------------------------------------------- attention

const SEV = {
  critical: { icon: CircleAlert, cls: 'text-fail' },
  warning: { icon: TriangleAlert, cls: 'text-warn' },
  info: { icon: Info, cls: 'text-run' },
}

function AttentionList({ items, now }: { items: Attention[]; now: number }) {
  return (
    <section aria-label="Needs attention" className="min-w-0">
      <SectionTitle title="Needs attention" count={items.length} />
      <ul className="overflow-hidden rounded-[10px] border border-border bg-surface shadow-card">
        {items.slice(0, 8).map((a, i) => {
          const s = SEV[a.severity] ?? SEV.info
          const Icon = s.icon
          const body = (
            <>
              <Icon className={cn('mt-0.5 h-4 w-4 shrink-0', s.cls)} aria-hidden />
              <span className="min-w-0 flex-1">
                <span className="block text-[13px] font-medium text-fg">{a.title}</span>
                {a.detail && <span className="block truncate text-[12px] text-muted">{a.detail}</span>}
              </span>
              {a.at && <span className="tabular shrink-0 text-[11.5px] text-subtle">{formatRelative(a.at, now)}</span>}
              {a.route && <ArrowRight className="h-3.5 w-3.5 shrink-0 text-subtle" aria-hidden />}
            </>
          )
          return (
            <li key={a.key} className={cn('rise-in', i > 0 && 'border-t border-border')} style={{ '--i': i } as CSSProperties}>
              {a.route ? (
                <Link to={a.route} className="flex min-w-0 items-start gap-3 px-4 py-3 transition-colors hover:bg-hover">
                  {body}
                </Link>
              ) : (
                <div className="flex min-w-0 items-start gap-3 px-4 py-3">{body}</div>
              )}
            </li>
          )
        })}
      </ul>
    </section>
  )
}

// ----------------------------------------------------------------- failing builds

const FAILING_CAP = 8

/** A repo's red main line or a pipeline awaiting approval: not the CI system, so calm, and each can be marked read. */
function FailingBuilds({ items, marks, now }: { items: Attention[]; marks: ReadMarks; now: number }) {
  const [showRead, setShowRead] = useState(false)
  const [all, setAll] = useState(false)
  if (!items.length) return null
  const unread = items.filter((a) => !marks.read.has(a.key))
  const read = items.filter((a) => marks.read.has(a.key))
  const settled = !unread.length && !showRead
  return (
    <section aria-label="Failing builds" className="min-w-0">
      <SectionTitle
        title="Failing builds"
        count={unread.length || undefined}
        aside={
          <span className="flex min-w-0 flex-wrap items-center justify-end gap-x-1">
            {unread.length > 0 && (
              <GhostButton onClick={marks.markAllRead}>
                <CheckCheck className="h-3.5 w-3.5" aria-hidden />
                Mark all read
              </GhostButton>
            )}
            {read.length > 0 && !settled && (
              <GhostButton onClick={() => setShowRead((v) => !v)}>{showRead ? 'Hide read' : `Show read (${read.length})`}</GhostButton>
            )}
          </span>
        }
      />
      {settled ? (
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 rounded-[10px] border border-dashed border-border-strong px-4 py-3 text-[13px] text-muted">
          <Check className="h-4 w-4 shrink-0 text-subtle" aria-hidden />
          <span>All failing builds marked read</span>
          <span className="text-subtle" aria-hidden>
            ·
          </span>
          <button type="button" onClick={() => setShowRead(true)} className="text-fg-2 transition-colors hover:text-fg">
            Show {read.length} read
          </button>
        </div>
      ) : (
        <ul className="overflow-hidden rounded-[10px] border border-border bg-surface shadow-card">
          {(all ? unread : unread.slice(0, FAILING_CAP)).map((a) => (
            <FailingRow key={a.key} a={a} read={false} marks={marks} now={now} />
          ))}
          {unread.length > FAILING_CAP && (
            <li className="border-t border-border">
              <button
                type="button"
                onClick={() => setAll((v) => !v)}
                aria-expanded={all}
                className="w-full px-4 py-2 text-left text-[12px] text-muted transition-colors hover:bg-hover hover:text-fg"
              >
                {all ? 'Show fewer' : `Show all ${unread.length}`}
              </button>
            </li>
          )}
          {showRead && read.map((a) => <FailingRow key={a.key} a={a} read marks={marks} now={now} />)}
        </ul>
      )}
    </section>
  )
}

function FailingRow({ a, read, marks, now }: { a: Attention; read: boolean; marks: ReadMarks; now: number }) {
  const s = describeStatus(a.key.startsWith('blocked:') ? 'blocked' : 'failure')
  const t = TONES[s.tone]
  const Icon = t.icon
  const who = a.repo && a.number != null ? `${repoShort(a.repo)} #${a.number}` : a.title
  const body = (
    <>
      <Icon role="img" aria-label={s.label} className={cn('mt-0.5 h-3.5 w-3.5 shrink-0', read ? 'text-subtle' : t.mark)} />
      <span className="min-w-0 flex-1">
        <span className={cn('block truncate text-[13px] font-medium', read ? 'text-muted' : 'text-fg')}>{a.title}</span>
        {a.detail && <span className={cn('block truncate text-[12px]', read ? 'text-subtle' : 'text-muted')}>{a.detail}</span>}
      </span>
      {a.at && <span className="tabular shrink-0 text-[11.5px] text-subtle">{formatRelative(a.at, now)}</span>}
    </>
  )
  return (
    <li className="flex min-w-0 items-center border-t border-border transition-colors first:border-t-0 hover:bg-hover">
      {a.route ? (
        <Link to={a.route} className="flex min-w-0 flex-1 items-start gap-3 py-2.5 pr-2 pl-4">
          {body}
        </Link>
      ) : (
        <div className="flex min-w-0 flex-1 items-start gap-3 py-2.5 pr-2 pl-4">{body}</div>
      )}
      <GhostButton
        onClick={() => (read ? marks.markUnread([a.key]) : marks.markRead([a.key]))}
        label={`Mark ${who} ${read ? 'unread' : 'read'}`}
        className="mr-2 shrink-0"
      >
        {read ? <Undo2 className="h-3.5 w-3.5" aria-hidden /> : <Check className="h-3.5 w-3.5" aria-hidden />}
        <span className="hidden sm:inline">{read ? 'Mark unread' : 'Mark read'}</span>
      </GhostButton>
    </li>
  )
}

/** The ghost button style from components/ui, with an accessible name of its own. */
function GhostButton({
  children,
  onClick,
  label,
  className,
}: {
  children: ReactNode
  onClick: () => void
  label?: string
  className?: string
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={label}
      className={cn(
        'inline-flex h-7 items-center gap-1.5 rounded-md px-2 text-[12px] font-medium whitespace-nowrap text-muted transition-colors hover:bg-selected hover:text-fg',
        className,
      )}
    >
      {children}
    </button>
  )
}

// ----------------------------------------------------------------- running

function Running({ d, now }: { d: NowOut; now: number }) {
  const last = d.activity[0]
  return (
    <section aria-label="Running now" className="min-w-0">
      <SectionTitle title="Running now" count={d.live.length || undefined} live={d.live.length > 0} />
      {d.live.length ? (
        <div className="grid min-w-0 gap-3 sm:grid-cols-2 2xl:grid-cols-3">
          {d.live.map((l, i) => (
            <LiveRunCard key={`${l.run.repo_id}-${l.run.number}`} live={l} now={now} className="rise-in" style={{ '--i': i } as CSSProperties} />
          ))}
        </div>
      ) : (
        <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 rounded-[10px] border border-dashed border-border-strong px-4 py-3.5 text-[13px] text-muted">
          <ShieldCheck className="h-4 w-4 shrink-0 text-subtle" aria-hidden />
          <span>Nothing running. All {d.slots.cap} slots are free.</span>
          {last && (
            <Link to={`/pipelines/${last.repo_id}/${last.number}`} className="min-w-0 truncate text-fg-2 hover:text-fg">
              Last: {repoShort(last.repo)} #{last.number}, {formatRelative(last.finished ?? last.created, now)}
            </Link>
          )}
        </div>
      )}
    </section>
  )
}

// ----------------------------------------------------------------- engines

function wholeMinutes(m: number): string {
  return m < 0.5 ? '0m' : formatDuration(Math.round(m) * 60)
}

/** Pipeline wall time, then busy slot time (parallel workflows each count). */
function TodayTime({ t }: { t: EngineToday }) {
  return (
    <span title="Pipeline time: each pipeline's first workflow start to its last workflow end. Slot time: every workflow's run time summed, so parallel workflows each count.">
      <span className="tabular text-fg-2">{wholeMinutes(t.wall_minutes ?? t.minutes)}</span> pipeline time ·{' '}
      <span className="tabular text-fg-2">{wholeMinutes(t.minutes)}</span> slot time
    </span>
  )
}

function uptime(s: number): string {
  const d = Math.floor(s / 86400)
  return d >= 1 ? `${d}d ${Math.floor((s % 86400) / 3600)}h` : formatDuration(s)
}

function compact(n: number): string {
  return n >= 10_000 ? `${Math.round(n / 1000)}k` : n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n)
}

function ratio(a?: number | null, b?: number | null): number | null {
  return a != null && b ? a / b : null
}

/** One Dagger engine VM per card: its slots, host load and today's work. */
function Engines() {
  const e = useEngines().data
  if (!e?.engines.length) return null
  return (
    <section aria-label="Dagger engines" className="min-w-0">
      <SectionTitle
        title="Dagger engines"
        count={e.engines.length}
        to="/engine"
        toLabel="Engine health"
        aside={<EnginesSummary e={e} className="hidden sm:inline" />}
      />
      <div className={cn('grid min-w-0 gap-3', e.engines.length > 1 && 'xl:grid-cols-2')}>
        {e.engines.map((h, i) => (
          <EngineCard key={h.key} h={h} className="rise-in" style={{ '--i': i } as CSSProperties} />
        ))}
      </div>
      <EnginesSummary e={e} className="mt-2 block sm:hidden" />
      {(e.problems.length > 0 || e.unassigned_agents.length > 0) && (
        <p className="mt-2 text-[12px] text-pretty text-muted">
          {e.unassigned_agents.length > 0 && (
            <span>
              Agents on no listed engine: {e.unassigned_agents.map((a) => `${a.name} (${a.running}/${a.capacity})`).join(', ')}.{' '}
            </span>
          )}
          {e.problems.join(' ')}
        </p>
      )}
    </section>
  )
}

function EnginesSummary({ e, className }: { e: EnginesOut; className?: string }) {
  const queued = e.queue.pending + e.queue.waiting_on_deps
  return (
    <span className={cn('tabular text-[12px] text-muted', className)}>
      {e.queue.available && (
        <>
          <span className={queued ? 'text-warn-ink' : undefined}>{queued ? `${queued} queued` : 'Queue empty'}</span>
          {e.queue.paused && <span className="text-warn-ink"> (paused)</span>}
          {' · '}
        </>
      )}
      today <span className="text-fg-2">{e.today.pipelines}</span> pipeline{e.today.pipelines === 1 ? '' : 's'},{' '}
      <TodayTime t={e.today} />
    </span>
  )
}

function EngineCard({ h, className, style }: { h: EngineHost; className?: string; style?: CSSProperties }) {
  const down = h.metrics && (!h.reachable || h.engine_active === false)
  const up = h.engine_uptime_s ?? h.uptime_s
  const mem = ratio(h.mem_used, h.mem_total)
  const disk = ratio(h.disk_used, h.disk_total)
  const cpu = h.cpu_pct != null ? h.cpu_pct / 100 : null
  const oom = oomBadge(h)
  return (
    <article
      aria-label={`Engine ${h.label}`}
      style={style}
      className={cn('@container min-w-0 rounded-[10px] border bg-surface shadow-card', down ? 'border-fail/40' : 'border-border', className)}
    >
      <header className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-0.5 border-b border-border px-4 py-2.5">
        <span className={cn('h-2 w-2 shrink-0 rounded-full', down ? 'bg-fail' : h.metrics ? 'bg-ok' : 'bg-idle')} aria-hidden />
        <h3 className="shrink-0 text-[13px] font-semibold text-fg">{h.label}</h3>
        <span className="mono min-w-0 flex-1 truncate text-[11.5px] text-subtle @max-lg:order-last @max-lg:basis-full">
          {[h.nodename, h.host].filter(Boolean).join(' · ')}
        </span>
        <span className={cn('ml-auto shrink-0 text-[12px]', down ? 'text-fail-ink' : 'text-muted')}>
          {!h.metrics ? 'No host metrics' : !h.reachable ? 'Unreachable' : h.engine_active === false ? 'Engine stopped' : 'Engine running'}
          {!down && h.reachable && h.sessions != null && (
            <span className="text-subtle">
              {' · '}
              {h.sessions} session{h.sessions === 1 ? '' : 's'}
            </span>
          )}
          {!down && h.reachable && up != null && <span className="text-subtle"> · up {uptime(up)}</span>}
        </span>
        {oom.count > 0 && (
          <span
            className="tabular shrink-0 rounded-[5px] bg-warn-soft px-1.5 text-[11.5px] leading-5 font-medium text-warn-ink"
            title={oom.title}
          >
            {oom.count} OOM kill{oom.count === 1 ? '' : 's'}
            {oom.window && <span className="font-normal"> · {oom.window}</span>}
          </span>
        )}
      </header>
      {h.reachable ? (
        <div className="grid min-w-0 gap-x-8 gap-y-4 px-4 py-3.5 @2xl:grid-cols-[minmax(0,1fr)_minmax(0,1.7fr)]">
          <EngineSlots h={h} />
          <div className="grid min-w-0 grid-cols-2 gap-x-5 gap-y-3.5 @4xl:grid-cols-4">
            <Meter
              label="CPU"
              share={cpu}
              value={cpu != null ? `${Math.round(h.cpu_pct ?? 0)}%` : '-'}
              hint={[
                h.ncpu && `${h.ncpu} cores`,
                h.load1 != null && `load ${h.load1.toFixed(1)}`,
                (h.iowait_pct ?? 0) >= 5 && `iowait ${Math.round(h.iowait_pct ?? 0)}%`,
              ]
                .filter(Boolean)
                .join(' · ')}
              warnAt={0.9}
            />
            <Meter
              label="Memory"
              share={mem}
              value={mem != null ? `${Math.round(mem * 100)}%` : '-'}
              hint={mem != null ? `${formatBytes(h.mem_used)} of ${formatBytes(h.mem_total)}` : undefined}
              title={
                h.engine_mem != null
                  ? `Engine container cgroup ${formatBytes(h.engine_mem)}${h.engine_mem_max != null ? ` of its ${formatBytes(h.engine_mem_max)} cap` : ''} (includes page cache)`
                  : undefined
              }
              warnAt={0.9}
            />
            <Meter
              label="Disk"
              share={disk}
              value={disk != null ? `${Math.round(disk * 100)}%` : '-'}
              hint={disk != null ? `${formatBytes(h.disk_used)} of ${formatBytes(h.disk_total)}` : undefined}
              warnAt={0.85}
              failAt={0.95}
            />
            <Meter
              label="Cache"
              share={ratio(h.cache_bytes, h.cache_total)}
              unknown={h.cache_bytes == null}
              value={
                h.cache_bytes != null
                  ? formatBytes(h.cache_bytes)
                  : h.cache_entries != null
                    ? `${compact(h.cache_entries)} entries`
                    : '-'
              }
              hint={
                h.cache_bytes == null
                  ? 'size not exported yet'
                  : h.cache_total
                    ? `of ${formatBytes(h.cache_total)} ${h.cache_total === h.disk_total ? 'disk' : 'cache disk'}`
                    : 'Dagger build cache'
              }
              title={
                h.cache_bytes == null && h.cache_entries != null
                  ? `${h.cache_entries.toLocaleString()} dagql cache entries; the cache's size on disk is not exported yet`
                  : undefined
              }
              warnAt={0.85}
              failAt={0.95}
            />
          </div>
        </div>
      ) : h.metrics ? (
        <div className="grid min-w-0 gap-x-8 gap-y-3 px-4 py-3.5 @2xl:grid-cols-[minmax(0,1fr)_minmax(0,1.7fr)]">
          <EngineSlots h={h} />
          <p className="self-center text-[12.5px] text-pretty text-fail-ink">{h.problem ?? 'No metrics from this host.'}</p>
        </div>
      ) : (
        <div className="grid min-w-0 gap-x-8 gap-y-3 px-4 py-3.5 @2xl:grid-cols-[minmax(0,1fr)_minmax(0,1.7fr)]">
          <EngineSlots h={h} />
          <p className="self-center text-[12.5px] text-pretty text-muted">
            Known from its Woodpecker agents. Add it to <span className="mono">ENGINE_HOSTS</span> for CPU, memory, disk and cache.
          </p>
        </div>
      )}
      <footer className="flex min-w-0 flex-wrap gap-x-1.5 rounded-b-[10px] border-t border-border bg-surface-2 px-4 py-2 text-[12px] text-muted">
        <span>Today</span>
        <span>
          <span className="tabular text-fg-2">{h.today.pipelines}</span> pipeline{h.today.pipelines === 1 ? '' : 's'} ·{' '}
          <TodayTime t={h.today} />
        </span>
      </footer>
    </article>
  )
}

/** This engine's agent slots: one cell per slot, filled while a workflow runs in it. */
function EngineSlots({ h }: { h: EngineHost }) {
  const cells = Math.max(h.slots, h.running)
  const full = h.slots > 0 && h.running >= h.slots
  return (
    <div className="min-w-0">
      <div className="flex items-baseline justify-between gap-3">
        <span className="text-[12px] text-muted">Workflows</span>
        <span className="tabular text-[12px] text-muted">
          <span className={cn('text-[20px] leading-6 font-semibold tracking-[-0.02em]', full ? 'text-warn-ink' : 'text-fg')}>{h.running}</span>{' '}
          / {h.slots} slots
        </span>
      </div>
      {cells > 0 ? (
        <div
          className="mt-2 grid gap-1"
          style={{ gridTemplateColumns: `repeat(${Math.min(cells, 10)}, minmax(0, 1fr))` }}
          role="img"
          aria-label={`${h.running} of ${h.slots} slots busy`}
        >
          {Array.from({ length: cells }, (_, i) => (
            <span
              key={i}
              className={cn(
                'h-2.5 rounded-[3px] transition-colors duration-300',
                i < h.running ? 'bg-run' : 'bg-track-strong',
              )}
            />
          ))}
        </div>
      ) : (
        <div className="mt-2 text-[12px] text-fail-ink">No agent online</div>
      )}
      {h.agents.length > 0 && (
        <ul className="mt-2 flex min-w-0 flex-wrap gap-x-3 gap-y-0.5 text-[11.5px] text-subtle">
          {h.agents.map((a) => (
            <li key={a.id} className={cn('mono min-w-0 truncate', !a.online && 'text-fail-ink')} title={a.online ? `${a.name}: ${a.running} of ${a.capacity} running` : `${a.name}: offline`}>
              {a.name} <span className="tabular">{a.online ? `${a.running}/${a.capacity}` : 'offline'}</span>
              {a.paused && ' · paused'}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

function Meter({
  label,
  share,
  value,
  hint,
  warnAt,
  failAt,
  unknown,
  title,
}: {
  title?: string
  label: string
  share: number | null
  value: string
  hint?: string
  warnAt?: number
  failAt?: number
  unknown?: boolean
}) {
  const tone = share == null ? null : failAt != null && share >= failAt ? 'fail' : warnAt != null && share >= warnAt ? 'warn' : null
  return (
    <div className="min-w-0">
      <div className="flex items-baseline justify-between gap-2 text-[12px]">
        <span className="truncate text-muted">{label}</span>
        <span className={cn('tabular shrink-0 font-medium', tone ? TONES[tone].ink : unknown ? 'text-subtle' : 'text-fg')}>{value}</span>
      </div>
      <div
        className="relative mt-1.5 h-1.5 overflow-hidden rounded-full bg-track"
        role="meter"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={share != null ? Math.round(share * 100) : undefined}
      >
        {share != null ? (
          <span
            className={cn('glide absolute inset-y-0 left-0 rounded-full', tone ? TONES[tone].dot : 'bg-bar')}
            style={{ width: `${Math.max(2, Math.min(100, share * 100))}%` }}
          />
        ) : unknown ? (
          <span className="hatch absolute inset-0 opacity-50" />
        ) : null}
      </div>
      {hint && (
        <div className="mt-1 truncate text-[11.5px] text-subtle" title={title ?? hint}>
          {hint}
        </div>
      )}
    </div>
  )
}

// ----------------------------------------------------------------- repos

const HEALTH = {
  healthy: { label: 'Healthy', cls: 'text-ok-ink', dot: 'bg-ok' },
  flaky: { label: 'Flaky', cls: 'text-warn-ink', dot: 'bg-warn' },
  failing: { label: 'Main red', cls: 'text-fail-ink', dot: 'bg-fail' },
  idle: { label: 'Idle', cls: 'text-subtle', dot: 'bg-idle' },
}

function Repos({ tiles, now }: { tiles: RepoTile[]; now: number }) {
  return (
    <section aria-label="Repositories" className="min-w-0">
      <SectionTitle title="Repositories" count={tiles.length} to="/repos" toLabel="All repos" />
      <ul className="overflow-hidden rounded-[10px] border border-border bg-surface shadow-card">
        {tiles.map((t, i) => {
          const h = HEALTH[t.health.state] ?? HEALTH.idle
          const last = t.repo.last_pipeline
          return (
            <li key={t.repo.id} className={cn(i > 0 && 'border-t border-border')}>
              <Link
                to={`/repos/${t.repo.id}`}
                className="grid min-w-0 grid-cols-[auto_minmax(0,1fr)_auto] items-center gap-x-4 gap-y-1 px-4 py-2.5 transition-colors hover:bg-hover md:grid-cols-[auto_minmax(0,1fr)_140px_68px_92px]"
              >
                <RepoGlyph repo={t.repo.full_name} size="md" />
                <span className="min-w-0">
                  <span className="flex min-w-0 items-center gap-2">
                    <span className="truncate text-[13px] font-medium text-fg">{repoShort(t.repo.full_name)}</span>
                    <TargetChip target={t.repo.target} className="hidden sm:inline-flex" />
                  </span>
                  <span className="flex min-w-0 items-center gap-1.5 text-[11.5px] whitespace-nowrap text-muted">
                    <span className={cn('h-1.5 w-1.5 shrink-0 rounded-full', h.dot)} aria-hidden />
                    <span className={h.cls}>{h.label}</span>
                    <span className="text-subtle">·</span>
                    <span className="tabular">{formatPercent(t.health.success_rate_7d)} 7d</span>
                    {last && (
                      <>
                        <span className="hidden text-subtle sm:inline">·</span>
                        <span className="hidden min-w-0 truncate sm:inline">{formatRelative(last.finished ?? last.created, now)}</span>
                      </>
                    )}
                  </span>
                </span>
                <RecentStrip runs={t.strip} className="hidden justify-end md:flex" height={26} />
                <span className="tabular hidden text-right text-[12px] text-fg-2 md:block" title="CI p50 (7 days)">
                  {formatDuration(t.ci_p50)}
                </span>
                <span className="tabular inline-flex items-center justify-end gap-1.5 text-right text-[11.5px] whitespace-nowrap text-muted" title="Roadrunner deploys, 30 days">
                  {t.failsafe_deploys_30d ? (
                    <>
                      <span className="h-1.5 w-1.5 rounded-full bg-shipped" aria-hidden />
                      {t.failsafe_deploys_30d} deploy{t.failsafe_deploys_30d > 1 ? 's' : ''}
                    </>
                  ) : (
                    <span className="text-subtle">-</span>
                  )}
                </span>
              </Link>
            </li>
          )
        })}
      </ul>
    </section>
  )
}

// ----------------------------------------------------------------- activity

function Activity({ d, now }: { d: NowOut; now: number }) {
  const items = d.activity.slice(0, 14)
  return (
    <section aria-label="Recent activity" className="min-w-0">
      <SectionTitle title="Recent activity" to="/runs" toLabel="All runs" />
      <div className="overflow-hidden rounded-[10px] border border-border bg-surface shadow-card">
        {items.map((r, i) => (
          <RunRow
            key={`${r.repo_id}-${r.number}`}
            run={r}
            now={now}
            compact
            className={cn(i > 0 && 'border-t border-border')}
          />
        ))}
        {!items.length && <div className="px-4 py-6 text-[13px] text-muted">No runs yet.</div>}
      </div>
    </section>
  )
}

// ----------------------------------------------------------------- footnotes

function Footnotes({ d, now }: { d: NowOut; now: number }) {
  return (
    <section className="grid min-w-0 gap-3 text-[12px] text-muted sm:grid-cols-2 xl:grid-cols-3">
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 rounded-[10px] border border-border px-4 py-3">
        <span className="font-medium text-fg-2">Updated</span>
        <span className="tabular">{formatRelative(d.generated_at, now)}</span>
        {!d.configured && <span className="text-warn-ink">· history unavailable (no database)</span>}
        {d.problems.map((p) => (
          <span key={p} className="text-fail-ink">
            · {p}
          </span>
        ))}
      </div>
    </section>
  )
}

// ----------------------------------------------------------------- bits

export function SectionTitle({
  title,
  count,
  live,
  to,
  toLabel,
  aside,
}: {
  title: string
  count?: number
  live?: boolean
  to?: string
  toLabel?: string
  aside?: ReactNode
}) {
  return (
    <div className="mb-2.5 flex min-w-0 items-center gap-2">
      <h2 className="text-[13px] font-semibold text-fg">{title}</h2>
      {live && <span className="breathe h-1.5 w-1.5 rounded-full bg-run" aria-label="live" />}
      {count != null && <span className="tabular text-[12px] text-subtle">{count}</span>}
      <span className="flex-1" />
      {aside}
      {to && (
        <Link to={to} className="inline-flex items-center gap-1 text-[12px] text-muted transition-colors hover:text-fg">
          {toLabel ?? 'View all'}
          <ArrowRight className="h-3 w-3" aria-hidden />
        </Link>
      )}
    </div>
  )
}

function NowSkeleton() {
  return (
    <div className="space-y-6" aria-busy="true">
      <Skeleton className="h-[220px] w-full rounded-[12px]" />
      <Skeleton className="h-14 w-full rounded-[10px]" />
      <div className="grid gap-6 2xl:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)]">
        <Skeleton className="h-[420px] rounded-[10px]" />
        <Skeleton className="h-[420px] rounded-[10px]" />
      </div>
    </div>
  )
}
