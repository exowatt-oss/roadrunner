import { useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { ShieldAlert } from 'lucide-react'

import {
  useBacktest,
  useLanes,
  useOutage,
  useOutageTimeline,
  useRoadrunnerRepos,
  useSetLane,
  useSetMode,
  useSetOverride,
  useWebhookHealth,
} from '@/api/hooks'
import type {
  BacktestIncident,
  BacktestOut,
  FleetMode,
  LaneMode,
  LanesOut,
  OutageEvent,
  OutageMode,
  OutageOut,
  OutageSample,
  OutageTimeline,
  RepoLane,
  RoadrunnerRepo,
  WebhookHealthOut,
} from '@/api/types'
import { RepoGlyph } from '@/components/run'
import { StatusIcon } from '@/components/status'
import { Button, Empty, ExtLink, PageBody, PageHeader, Panel, Segmented, Skeleton, Stat, Time } from '@/components/ui'
import { useAuth } from '@/lib/auth'
import { cn, formatAbsolute, shortSha } from '@/lib/format'
import {
  MODE_LABEL,
  PRIMARY_VERDICT,
  backtestBars,
  eventLabel,
  eventTone,
  minutes,
  pctOf,
  segments,
  type SegState,
} from '@/lib/outage'
import { TONES, type Tone } from '@/lib/status'
import { useNow } from '@/lib/useNow'

const SIGNAL_TONE = { ok: 'ok', bad: 'fail', unknown: 'off' } as const
const SIGNAL_TEXT = { ok: 'OK', bad: 'Bad', unknown: 'Unknown' } as const

// Timeline fills. Quiet when healthy so only trouble stands out; status hues
// keep their reserved meaning and every row has a text label + legend.
const FILL: Record<SegState, string> = {
  ok: 'var(--track-strong)',
  off: 'var(--track-strong)',
  bad: 'var(--fail)',
  on: 'var(--warn)',
  unknown: 'url(#outage-hatch)',
  gap: 'transparent',
}
const SEG_TEXT: Record<SegState, string> = {
  ok: 'OK',
  off: 'GitHub Actions',
  bad: 'Bad',
  on: 'Roadrunner',
  unknown: 'Unknown',
  gap: 'No samples',
}

export function OutagePage() {
  const { data, isLoading, error, refetch } = useOutage()
  const now = useNow(15_000)

  return (
    <>
      <PageHeader
        title="Failsafe"
        subtitle="GitHub Actions health and Roadrunner"
        actions={data?.configured ? <OverrideControl data={data} /> : undefined}
      />
      <PageBody>
        {isLoading && <Skeleton className="h-64 w-full" />}
        {error && (
          <Panel>
            <div className="flex items-start gap-3 px-6 py-8 text-[13px]">
              <StatusIcon status="error" />
              <div>
                <div className="font-semibold text-fg">Can't load the watcher state</div>
                <p className="mt-1 text-muted">{error instanceof Error ? error.message : 'Unknown error'}</p>
                <Button className="mt-3" onClick={() => void refetch()}>
                  Retry
                </Button>
              </div>
            </div>
          </Panel>
        )}
        {data && (
          <div className="flex flex-col gap-5">
            {data.problems.length > 0 && <Problems problems={data.problems} />}
            <div className="grid gap-5 xl:grid-cols-[minmax(0,5fr)_minmax(0,7fr)]">
              <LanePanel data={data} now={now} />
              <div className="flex min-w-0 flex-col gap-5">
                <SignalsPanel data={data} now={now} />
                <WebhookHealthPanel now={now} />
                <RoadrunnerFirstPanel now={now} />
                <RoadrunnerPrimaryPanel now={now} />
              </div>
            </div>
            <TimelinePanel now={now} />
            <EventsPanel events={data.events} now={now} />
            <BacktestPanel />
          </div>
        )}
      </PageBody>
    </>
  )
}

function Problems({ problems }: { problems: string[] }) {
  return (
    <div className="flex items-start gap-2 rounded-[10px] border border-warn/30 bg-warn-soft px-4 py-3 text-[13px] text-warn-ink">
      <StatusIcon status="degraded" className="mt-0.5" />
      <div className="min-w-0 break-words">
        <span className="font-semibold">Watcher is not fully wired: </span>
        {problems.join(' · ')}
      </div>
    </div>
  )
}

// ---------------------------------------------------------------- lane

function Row({ label, children, stacked }: { label: string; children: React.ReactNode; stacked?: boolean }) {
  return (
    <div
      className={cn(
        'grid gap-x-4 gap-y-0.5 py-2.5 text-[13px]',
        stacked ? 'grid-cols-1 gap-y-1' : 'grid-cols-[minmax(0,7.5rem)_minmax(0,1fr)] max-sm:grid-cols-1',
      )}
    >
      <dt className="text-muted">{label}</dt>
      <dd className="min-w-0 break-words text-fg">{children}</dd>
    </div>
  )
}

function autoText(d: OutageOut, now: number): React.ReactNode {
  const t = d.thresholds
  if (d.tripped) {
    if (d.healthy_since) {
      const healthyMin = Math.max(0, Math.floor((now - Date.parse(d.healthy_since)) / 60_000))
      return `Tripped; healthy for ${healthyMin} of ${t.clear_minutes} min needed to clear`
    }
    return (
      <>
        Tripped <Time iso={d.auto_changed_at} now={now} />; waiting for {t.clear_minutes} min of healthy samples
      </>
    )
  }
  if (d.bad_streak > 0) return `${d.bad_streak} of ${t.trip_samples} consecutive bad samples needed to trip`
  return `Healthy. Trips after ${t.trip_samples} consecutive bad samples (one a minute); clears after ${t.clear_minutes} min healthy.`
}

function LanePanel({ data: d, now }: { data: OutageOut; now: number }) {
  const woodpecker = d.lane === 'woodpecker'
  return (
    <Panel title="Lane in control">
      <div className="px-4 pt-4 pb-3">
        <div className="flex items-center gap-3">
          <span
            className={cn(
              'flex h-10 w-10 shrink-0 items-center justify-center rounded-[10px]',
              woodpecker ? 'bg-warn-soft' : 'bg-ok-soft',
            )}
          >
            <StatusIcon
              tone={woodpecker ? 'warn' : 'ok'}
              className="h-5 w-5"
              title={woodpecker ? 'Roadrunner deploying' : 'GitHub Actions deploying'}
            />
          </span>
          <div className="min-w-0">
            <div className="text-[18px] leading-6 font-semibold tracking-[-0.015em] text-fg">
              {woodpecker ? 'Roadrunner' : 'GitHub Actions'}
            </div>
            {d.effective_changed_at && (
              <div className="text-[12.5px] text-muted">
                in control since <Time iso={d.effective_changed_at} now={now} />
              </div>
            )}
          </div>
        </div>
        <p className="mt-3 text-[13px] text-pretty text-muted">
          {woodpecker
            ? 'ci_failsafe_deploy is on. Woodpecker deploys main only where GitHub Actions has not deployed and cannot still deploy (interlock).'
            : 'ci_failsafe_deploy is off. Woodpecker runs CI only; every deploy is GitHub Actions’.'}{' '}
          GitHub Actions never knows about Roadrunner; Roadrunner always yields to it. Roadrunner-first and
          Roadrunner-primary repositories (right) are not switched by this lane: Roadrunner deploys them every time.
        </p>
      </div>
      <dl className="divide-y divide-row border-t border-border px-4 pb-1">
        <Row label="Mode">
          <span className="font-medium">{MODE_LABEL[d.mode]}</span>
          {d.mode !== 'auto' && d.mode_actor && (
            <span className="text-muted">
              {' '}
              by {d.mode_actor} <Time iso={d.mode_changed_at} now={now} />
            </span>
          )}
          {d.mode !== 'auto' && d.mode_reason && <div className="text-muted">“{d.mode_reason}”</div>}
          {d.mode !== 'auto' && d.mode_expires_at && Date.parse(d.mode_expires_at) > now && (
            <div className="text-muted">
              returns to auto in {minutes(Math.ceil((Date.parse(d.mode_expires_at) - now) / 60_000))}
            </div>
          )}
        </Row>
        <Row label="Watcher">{autoText(d, now)}</Row>
        <Row label="Last sample">
          {d.last_sample_at ? <Time iso={d.last_sample_at} now={now} /> : 'none yet'}
          {d.stale && (
            <span className="ml-2 inline-flex items-center gap-1 text-warn-ink">
              <StatusIcon status="degraded" className="h-3.5 w-3.5" /> stale (expected every minute)
            </span>
          )}
        </Row>
        <Row label="Deploy switch" stacked>
          <div className="mb-1.5 text-[12px] text-muted">
            <span className="mono">ci_failsafe_deploy</span> per repository
          </div>
          <ul className="grid grid-cols-[repeat(auto-fill,minmax(min(100%,12rem),1fr))] gap-1.5">
            {d.repos.map((r) => (
              <li
                key={r.repo}
                className="flex min-w-0 items-center gap-2 rounded-[7px] border border-border px-2 py-1.5"
                title={r.secret_applied_at ? `${r.repo} · set ${new Date(r.secret_applied_at).toLocaleString()}` : r.repo}
              >
                <RepoGlyph repo={r.repo} size="sm" />
                <span className="min-w-0 flex-1 truncate text-[12.5px]">{r.repo.split('/').pop()}</span>
                {r.lane_mode === 'roadrunner_first' ? (
                  <span
                    title={
                      r.lane === 'github-actions'
                        ? 'Roadrunner-first, on its GitHub Actions fallback right now'
                        : 'Roadrunner-first: Roadrunner deploys every push (switch always on)'
                    }
                    className={cn(
                      'mono shrink-0 rounded-[4px] px-1.5 text-[11px] leading-[18px] font-medium',
                      r.lane === 'github-actions' ? 'bg-warn-soft text-warn-ink' : 'bg-ok-soft text-ok-ink',
                    )}
                  >
                    {r.lane === 'github-actions' ? 'fallback' : 'rr-first'}
                  </span>
                ) : (
                  <span
                    className={cn(
                      'mono shrink-0 rounded-[4px] px-1.5 text-[11px] leading-[18px]',
                      r.secret === 'on' ? 'bg-warn-soft font-medium text-warn-ink' : 'bg-selected text-muted',
                    )}
                  >
                    {r.secret ?? '-'}
                  </span>
                )}
              </li>
            ))}
          </ul>
        </Row>
        {d.guard_until && Date.parse(d.guard_until) > now && (
          <Row label="Guard">
            Cancelling queued GitHub deploy runs for Roadrunner-deployed (or older) commits for another{' '}
            {minutes(Math.ceil((Date.parse(d.guard_until) - now) / 60_000))}
          </Row>
        )}
        <WorkflowsRow data={d} />
        <Row label="Notifications">
          {d.slack.mode === 'enabled'
            ? `Slack ${d.slack.channel}`
            : d.slack.mode === 'dry_run'
              ? `Slack dry run (${d.slack.channel}), rendered into the log, not sent`
              : 'Slack off (no channel yet)'}
        </Row>
        {!d.actuate && <Row label="Actuation">Observe only, the watcher logs but never flips switches</Row>}
      </dl>
    </Panel>
  )
}

function WorkflowsRow({ data: d }: { data: OutageOut }) {
  const rows = d.workflows ?? []
  const pending = rows.filter((w) => w.disabled_by && !w.restored_at && w.phase !== 'done')
  const human = rows.filter((w) => w.baseline_state !== 'active' && w.phase !== 'done')
  if (!pending.length && !human.length) return null
  const names = (ws: typeof rows) => ws.map((w) => `${w.repo}:${w.workflow}`).join('\n')
  return (
    <Row label="GHA workflows">
      {pending.length > 0 && (
        <div title={names(pending)}>
          {pending.length} deploy workflow{pending.length === 1 ? '' : 's'} disabled during this window, re-enabled
          automatically when the lane returns to GitHub Actions
        </div>
      )}
      {human.length > 0 && (
        <div className="text-muted" title={names(human)}>
          {human.length} already disabled before the window, never re-enabled by the watcher
        </div>
      )}
    </Row>
  )
}

// ---------------------------------------------------------------- override

const CONSEQUENCE: Record<OutageMode, string> = {
  force_on:
    'Woodpecker gets the deploy switch for every enabled repo now, whatever the signals say. Deploys still pass the interlock: nothing GitHub Actions has deployed, or still might, is touched. GitHub deploy runs stuck in the queue are cancelled.',
  force_off:
    'GitHub Actions keeps every deploy, even during an outage. The watcher keeps sampling and logging.',
  force_on_outage:
    'Forced on, and the watcher also disables the GitHub Actions deploy workflow of every enabled repo (only those active now) to simulate an outage. It re-enables exactly those when the lane returns to GitHub Actions.',
  auto: 'The watcher decides from the signals again: trip after consecutive bad samples, clear after a sustained healthy window.',
}

function OverrideControl({ data }: { data: OutageOut }) {
  const [target, setTarget] = useState<OutageMode | null>(null)
  return (
    <>
      <div className="flex items-center gap-2">
        <span className="text-[12px] text-muted">Override</span>
        <Segmented
          label="Failsafe override"
          value={data.mode}
          onChange={(m) => setTarget(m)}
          options={(['auto', 'force_on', 'force_off', 'force_on_outage'] as const).map((m) => ({
            value: m,
            label: MODE_LABEL[m],
            title: CONSEQUENCE[m],
          }))}
        />
      </div>
      {target && (
        <ConfirmDialog
          target={target}
          current={data.mode}
          maxHours={data.override_max_hours ?? 3}
          onClose={() => setTarget(null)}
        />
      )}
    </>
  )
}

function ConfirmDialog({
  target,
  current,
  maxHours,
  onClose,
}: {
  target: OutageMode
  current: OutageMode
  maxHours: number
  onClose: () => void
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const { user } = useAuth()
  const [reason, setReason] = useState('')
  const mut = useSetOverride()
  useEffect(() => {
    const el = ref.current
    if (el && !el.open) el.showModal()
  }, [])
  const ok = reason.trim().length >= 3 && !mut.isPending
  const title =
    target === 'force_on'
      ? 'Force Roadrunner on?'
      : target === 'force_off'
        ? 'Force Roadrunner off?'
        : target === 'force_on_outage'
          ? 'Start an outage drill?'
          : 'Return to automatic?'
  return (
    <dialog
      ref={ref}
      onClose={onClose}
      aria-labelledby="override-title"
      className="pop-in m-auto w-[min(32rem,calc(100vw-2rem))] rounded-xl border border-border bg-surface p-0 text-fg shadow-pop backdrop:bg-overlay"
    >
      <form
        method="dialog"
        className="flex flex-col gap-4 p-5"
        onSubmit={(e) => {
          e.preventDefault()
          if (!ok) return
          mut.mutate({ mode: target, reason: reason.trim() }, { onSuccess: () => ref.current?.close() })
        }}
      >
        <div className="flex items-start gap-3">
          <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[10px] bg-warn-soft">
            <ShieldAlert className="h-[18px] w-[18px] text-warn-ink" aria-hidden />
          </span>
          <div className="min-w-0">
            <h2 id="override-title" className="text-[15px] font-semibold">
              {title}
            </h2>
            <p className="mt-1 text-[13px] text-pretty text-muted">
              {MODE_LABEL[current]} → <b className="font-medium text-fg">{MODE_LABEL[target]}</b>. {CONSEQUENCE[target]}
            </p>
          </div>
        </div>
        <label className="flex flex-col gap-1 text-[13px]">
          <span className="font-medium">Reason (logged)</span>
          <textarea
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            rows={2}
            maxLength={300}
            required
            placeholder="e.g. GitHub incident #…, Actions queue stuck"
            className="rounded-md border border-border bg-surface px-2.5 py-1.5 text-[13px] text-fg placeholder:text-subtle focus:border-border-strong focus:outline-none"
          />
        </label>
        <p className="text-[12px] text-muted">
          Recorded as <b className="font-medium text-fg">{user?.email ?? 'you'}</b> in the event log. Applied within seconds.
          {target !== 'auto' && ` Returns to auto by itself after ${maxHours} h.`}
        </p>
        {mut.error && (
          <p className="text-[13px] text-fail-ink">
            {mut.error instanceof Error ? mut.error.message : 'Override failed'}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <Button onClick={() => ref.current?.close()}>Cancel</Button>
          <button
            type="submit"
            disabled={!ok}
            className="inline-flex h-7 items-center rounded-md bg-brand px-3 text-[12px] font-medium text-white transition-colors hover:bg-brand/90 disabled:opacity-40"
          >
            {mut.isPending ? 'Applying…' : `Confirm: ${MODE_LABEL[target]}`}
          </button>
        </div>
      </form>
    </dialog>
  )
}

// ---------------------------------------------------------------- signals

function SignalsPanel({ data: d, now }: { data: OutageOut; now: number }) {
  const t = d.thresholds
  return (
    <Panel
      title="Signals"
      className="flex flex-col"
      bodyClassName="flex flex-1 flex-col"
      aside={
        d.last_sample_at ? (
          <span>
            sampled <Time iso={d.last_sample_at} now={now} />
          </span>
        ) : undefined
      }
    >
      <ul className="divide-y divide-row">
        {d.signals.map((s) => (
          <li key={s.key} className="flex items-start gap-3 px-4 py-3">
            <StatusIcon tone={SIGNAL_TONE[s.state]} className="mt-0.5" title={SIGNAL_TEXT[s.state]} />
            <div className="min-w-0 flex-1">
              <div className="flex items-start justify-between gap-x-3">
                <span className="min-w-0 text-[13px] font-medium text-fg">{s.label}</span>
                <span
                  className={cn(
                    'shrink-0 rounded-[5px] px-1.5 text-[11.5px] leading-5 font-medium',
                    TONES[SIGNAL_TONE[s.state]].ink,
                    TONES[SIGNAL_TONE[s.state]].chip,
                  )}
                >
                  {SIGNAL_TEXT[s.state]}
                </span>
              </div>
              <div className="mt-0.5 text-[12.5px] break-words text-muted">{s.detail || '-'}</div>
            </div>
          </li>
        ))}
      </ul>
      <p className="mt-auto rounded-b-[10px] border-t border-border bg-surface-2 px-4 py-2.5 text-[12px] text-pretty text-muted">
        A sample is bad if any signal is bad; unknown never counts. Probes watch the deploy workflow of each enabled
        repo: no run {t.missing_run_minutes} min after a main push, or any run queued over {t.stuck_queued_minutes}{' '}
        min.
      </p>
    </Panel>
  )
}

// ---------------------------------------------------------------- webhook health

const WEBHOOK_TONE = { ok: 'ok', degraded: 'warn', down: 'fail', unknown: 'off', unconfigured: 'off' } as const
const WEBHOOK_TEXT = { ok: 'OK', degraded: 'Degraded', down: 'Down', unknown: 'Unknown', unconfigured: 'Not set' } as const

function webhookHeadline(w: WebhookHealthOut): string {
  if (w.state === 'ok') return 'Every lane commit has a pipeline'
  if (w.state === 'unconfigured') return 'Not connected yet'
  return w.detail ?? 'Unknown'
}

/** wp-reconciler: GitHub → Woodpecker webhook deliveries, and the safety net behind them. */
function WebhookHealthPanel({ now }: { now: number }) {
  const { data: w } = useWebhookHealth()
  if (!w) return null
  const tone = WEBHOOK_TONE[w.state]
  const pct = w.deliveries_24h ? (w.failed_24h / w.deliveries_24h) * 100 : 0
  return (
    <Panel
      title="Webhook health"
      aside={
        w.last_delivery_at ? (
          <span>
            last delivery <Time iso={w.last_delivery_at} now={now} />
          </span>
        ) : undefined
      }
    >
      <div className="flex items-start gap-3 px-4 pt-3.5 pb-1">
        <StatusIcon tone={tone} className="mt-0.5" title={WEBHOOK_TEXT[w.state]} />
        <div className="flex min-w-0 flex-1 items-start justify-between gap-x-3">
          <span className={cn('min-w-0 text-[13px] font-medium text-pretty', w.state === 'ok' ? 'text-fg' : TONES[tone].ink)}>
            {webhookHeadline(w)}
          </span>
          <span className={cn('shrink-0 rounded-[5px] px-1.5 text-[11.5px] leading-5 font-medium', TONES[tone].ink, TONES[tone].chip)}>
            {WEBHOOK_TEXT[w.state]}
          </span>
        </div>
      </div>
      <dl className="grid grid-cols-3 gap-4 px-4 pt-2 pb-4 pl-11 max-sm:grid-cols-1">
        <Stat
          label="Failed deliveries · 24 h"
          value={w.failed_24h}
          tone={w.failed_24h ? 'text-warn-ink' : undefined}
          hint={w.deliveries_24h ? `of ${w.deliveries_24h.toLocaleString()} (${pct < 1 && pct > 0 ? '<1' : Math.round(pct)}%)` : undefined}
        />
        <Stat label="Redelivered · 24 h" value={w.redelivered_24h} />
        <Stat
          label="Reconciled · 24 h"
          value={w.reconciled_24h}
          hint={w.missing_now ? `${w.missing_now} commit${w.missing_now > 1 ? 's' : ''} waiting now` : 'sent straight to Woodpecker'}
        />
      </dl>
      {w.reconcilers.length > 0 && (
        <ul className="divide-y divide-row border-t border-border">
          {w.reconcilers.map((r) => (
            <li key={r.role} className="flex min-w-0 items-center gap-3 px-4 py-2.5 text-[12.5px]">
              <StatusIcon tone={r.alive ? 'ok' : 'fail'} title={r.alive ? 'alive' : 'down'} />
              <span className="min-w-0 flex-1 truncate">
                <span className="font-medium text-fg">{r.role === 'primary' ? 'Primary' : 'Secondary'}</span>
                <span className="mono ml-2 text-muted">{r.host}</span>
              </span>
              <span className={cn('shrink-0 text-right', r.alive ? 'text-muted' : TONES.fail.ink)}>
                {r.alive ? (r.standby ? 'standing by' : 'active') : 'down'}
                {r.last_tick_at && (
                  <span className="text-subtle">
                    {' · '}
                    <Time iso={r.last_tick_at} now={now} />
                  </span>
                )}
              </span>
            </li>
          ))}
        </ul>
      )}
      {w.failing_repos.length > 0 && (
        <div className="border-t border-border px-4 py-3">
          <div className="mb-1.5 text-[12px] text-muted">Failed deliveries by repository, last 24 h</div>
          <ul className="grid gap-1.5 sm:grid-cols-2">
            {w.failing_repos.map((r) => (
              <li
                key={r.repo}
                className="flex min-w-0 items-center gap-2 rounded-[7px] border border-border px-2 py-1.5"
                title={`${r.repo}: ${r.failed_24h} of ${r.deliveries_24h} deliveries failed`}
              >
                <RepoGlyph repo={r.repo} size="sm" />
                <span className="min-w-0 flex-1 truncate text-[12.5px]">{r.repo.split('/').pop()}</span>
                <span className="tabular shrink-0 rounded-[4px] bg-warn-soft px-1.5 text-[11px] leading-[18px] font-medium text-warn-ink">
                  {r.failed_24h}/{r.deliveries_24h}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}
      <p className="rounded-b-[10px] border-t border-border bg-surface-2 px-4 py-2.5 text-[12px] text-pretty text-muted">
        A lane commit without a pipeline is redelivered after 2 min and sent straight to Woodpecker after 3.5 min.
      </p>
    </Panel>
  )
}

// ---------------------------------------------------------------- Roadrunner-first

const FIRST_VERDICT: Record<string, { label: string; tone: Tone }> = {
  ...PRIMARY_VERDICT,
  deployed: { label: 'Roadrunner', tone: 'ok' },
  deployed_gha: { label: 'GitHub Actions', tone: 'ok' },
}

/** Watched repos whose default deploy lane is Roadrunner; GitHub Actions is only their automatic fallback. */
function RoadrunnerFirstPanel({ now }: { now: number }) {
  const { data } = useLanes()
  const [dialog, setDialog] = useState<{ repo: string; mode: LaneMode } | null>(null)
  const [fleetDialog, setFleetDialog] = useState(false)
  if (!data) return null
  const rf = data.repos.filter((r) => r.mode === 'roadrunner_first')
  const switched = data.repos.filter((r) => r.mode === 'gha_first')
  const h = data.health
  const t = data.thresholds
  const fleet = data.fleet ?? { mode: 'roadrunner' as const }
  const fleetGha = fleet.mode === 'gha'
  const back = rf.filter((r) => r.lane === 'github-actions').length
  const tone = h.down ? 'fail' : h.checked_at ? 'ok' : 'off'
  return (
    <Panel
      title="Roadrunner-first"
      aside={
        <>
          <span className={cn('inline-flex items-center gap-1.5', h.down && TONES.fail.ink)} title={h.detail ?? undefined}>
            <StatusIcon tone={tone} className="h-3.5 w-3.5" title={h.down ? 'down' : 'up'} />
            {h.down ? 'Roadrunner down' : h.checked_at ? 'Roadrunner up' : 'Not checked yet'}
          </span>
          {h.platform_checked_at && (
            <span
              className={cn('inline-flex items-center gap-1.5', h.platform_down && TONES.fail.ink)}
              title={h.platform_detail ?? undefined}
            >
              <StatusIcon tone={h.platform_down ? 'fail' : 'ok'} className="h-3.5 w-3.5" title={h.platform_down ? 'down' : 'up'} />
              {h.platform_down ? 'Apps platform down' : 'Apps platform up'}
            </span>
          )}
          <span>
            {rf.length} {rf.length === 1 ? 'repository' : 'repositories'}
            {back > 0 && ` · ${back} on GitHub Actions`}
          </span>
          <Button
            onClick={() => setFleetDialog(true)}
            title={fleetGha ? 'Return every Roadrunner-first repository to Roadrunner' : 'Move every Roadrunner-first repository to GitHub Actions'}
          >
            {fleetGha ? 'Fleet: back to Roadrunner' : 'Fleet: GitHub Actions'}
          </Button>
          <Button onClick={() => setDialog({ repo: '', mode: 'roadrunner_first' })}>Add</Button>
        </>
      }
    >
      {fleetGha && (
        <div className="flex items-start gap-2 border-b border-border bg-warn-soft px-4 py-2.5 text-[12.5px] text-warn-ink">
          <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
          <span className="min-w-0 text-pretty">
            <b className="font-medium">Fleet switch: GitHub Actions.</b> Every Roadrunner-first repository deploys with
            GitHub Actions and Roadrunner deploys nothing; nothing returns on its own.
            {fleet.updated_by && (
              <>
                {' '}
                Set by {fleet.updated_by}
                {fleet.updated_at && (
                  <>
                    {' '}
                    <Time iso={fleet.updated_at} now={now} />
                  </>
                )}
                {fleet.reason && <>: {fleet.reason}</>}.
              </>
            )}
          </span>
        </div>
      )}
      {!fleetGha && h.down && (
        <div className="flex items-start gap-2 border-b border-border bg-fail-soft px-4 py-2.5 text-[12.5px] text-fail-ink">
          <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
          <span className="min-w-0 text-pretty">
            <b className="font-medium">Automatic failover.</b> Roadrunner has been unhealthy for {t.down_minutes ?? 5}+ min
            ({h.detail}); every Roadrunner-first repository deploys with GitHub Actions until Roadrunner has been healthy for{' '}
            {t.resume_minutes} min.
          </span>
        </div>
      )}
      {rf.length === 0 && switched.length === 0 ? (
        <Empty className="py-6">No repository yet: every watched repository deploys with GitHub Actions first.</Empty>
      ) : (
        <ul className="divide-y divide-row">
          {rf.map((r) => (
            <FirstRow key={r.repo} r={r} now={now} onChange={(mode) => setDialog({ repo: r.repo, mode })} />
          ))}
          {switched.map((r) => (
            <FirstRow key={r.repo} r={r} now={now} onChange={(mode) => setDialog({ repo: r.repo, mode })} />
          ))}
        </ul>
      )}
      <p className="rounded-b-[10px] border-t border-border bg-surface-2 px-4 py-2.5 text-[12px] text-pretty text-muted">
        Roadrunner deploys every push; the GitHub Actions deploy workflow stays disabled. With no Roadrunner deploy{' '}
        {t.fallback_minutes} min after a push (or a failed one) GitHub Actions is re-enabled for that repository; with
        Roadrunner unhealthy for {t.down_minutes ?? 5} min in a row, for all of them. They return after{' '}
        {t.resume_minutes} min of Roadrunner health. {t.hold_after} fallbacks of one repository in a day hold it on
        GitHub Actions. An apps-platform outage is only an alert: GitHub Actions deploys through it
        too. A GitHub Actions outage changes nothing here.
      </p>
      {dialog && <LaneDialog data={data} target={dialog} onClose={() => setDialog(null)} />}
      {fleetDialog && <FleetDialog fleet={fleet} onClose={() => setFleetDialog(false)} />}
    </Panel>
  )
}

function laneChip(r: RepoLane): { label: string; tone: Tone } | null {
  if (r.mode !== 'roadrunner_first') return { label: 'GitHub Actions-first', tone: 'idle' }
  if (r.held) {
    return r.fallback_cause === 'fleet_ci_red'
      ? { label: 'Held: main CI red', tone: 'fail' }
      : { label: 'Held on GitHub Actions', tone: 'fail' }
  }
  if (r.lane !== 'github-actions') return null
  if (r.fallback_cause === 'fleet') return { label: 'Fleet: GitHub Actions', tone: 'warn' }
  if (r.fallback_cause === 'outage') return { label: 'Failover: GitHub Actions', tone: 'warn' }
  return { label: 'Fallback: GitHub Actions', tone: 'warn' }
}

function FirstRow({ r, now, onChange }: { r: RepoLane; now: number; onChange: (mode: LaneMode) => void }) {
  const c = r.last_check
  const first = r.mode === 'roadrunner_first'
  const v = FIRST_VERDICT[c.verdict ?? ''] ?? { label: 'Not checked', tone: 'off' as const }
  const lane = laneChip(r)
  const drill = r.drill_until && Date.parse(r.drill_until) > now
  return (
    <li className={cn('flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1.5 px-4 py-2.5 text-[12.5px]', !first && 'text-muted')}>
      <RepoGlyph repo={r.repo} size="sm" />
      <span className="min-w-0 flex-1 truncate" title={r.fallback_reason ?? c.detail ?? r.reason ?? r.repo}>
        <span className={cn('font-medium', first ? 'text-fg' : 'text-muted')}>{r.repo.split('/').pop()}</span>
        {first && c.sha && <span className="mono ml-2 text-muted">{shortSha(c.sha)}</span>}
        {first && c.at && (
          <span className="ml-2 text-subtle">
            <Time iso={c.at} now={now} />
          </span>
        )}
        {!first && r.reason && <span className="ml-2 text-subtle">{r.reason}</span>}
      </span>
      {drill && (
        <span className="shrink-0 rounded-[5px] bg-run-soft px-1.5 text-[11.5px] leading-5 font-medium text-run-ink" title={`by ${r.drill_by}`}>
          {r.drill_kind === 'outage' ? 'Failover drill' : 'Failure drill'}
        </span>
      )}
      {lane && (
        <span
          className={cn('shrink-0 rounded-[5px] px-1.5 text-[11.5px] leading-5 font-medium', TONES[lane.tone].ink, TONES[lane.tone].chip)}
          title={r.fallback_reason ?? undefined}
        >
          {lane.label}
        </span>
      )}
      {first && (
        <span
          className={cn('shrink-0 rounded-[5px] px-1.5 text-[11.5px] leading-5 font-medium', TONES[v.tone].ink, TONES[v.tone].chip)}
          title={c.detail}
        >
          {v.label}
        </span>
      )}
      {!first ? (
        <Button variant="ghost" onClick={() => onChange('roadrunner_first')} title="Roadrunner deploys it again; its GitHub Actions deploy workflow is disabled">
          Roadrunner-first
        </Button>
      ) : r.held ? (
        <Button variant="ghost" onClick={() => onChange('roadrunner_first')} title="Clear the hold: Roadrunner deploys it again">
          Re-arm
        </Button>
      ) : (
        <Button variant="ghost" onClick={() => onChange('gha_first')} title="GitHub Actions deploys it again; its workflow is restored">
          Switch back
        </Button>
      )}
    </li>
  )
}

/** Fleet switch: a dry run first (what would happen, repo by repo), then an explicit confirm. */
function FleetDialog({ fleet, onClose }: { fleet: FleetMode; onClose: () => void }) {
  const ref = useRef<HTMLDialogElement>(null)
  const { user } = useAuth()
  const target = fleet.mode === 'gha' ? 'roadrunner' : 'gha'
  const toGha = target === 'gha'
  const [reason, setReason] = useState('')
  const preview = useSetMode()
  const mut = useSetMode()
  const previewMutate = preview.mutate
  useEffect(() => {
    const el = ref.current
    if (el && !el.open) el.showModal()
    previewMutate({ scope: 'all', mode: target, reason: 'preview', dry_run: true })
  }, [previewMutate, target])
  const plan = preview.data
  const moving = plan?.plan.filter((p) => p.action === 'fall_back' || p.action === 'resume') ?? []
  const ok = (!toGha || reason.trim().length >= 3) && !mut.isPending && !!plan
  const err = mut.error ?? preview.error
  return (
    <dialog
      ref={ref}
      onClose={onClose}
      aria-labelledby="fleet-title"
      className="pop-in m-auto w-[min(34rem,calc(100vw-2rem))] rounded-xl border border-border bg-surface p-0 text-fg shadow-pop backdrop:bg-overlay"
    >
      <form
        method="dialog"
        className="flex flex-col gap-4 p-5"
        onSubmit={(e) => {
          e.preventDefault()
          if (!ok) return
          mut.mutate(
            { scope: 'all', mode: target, reason: reason.trim() || 'fleet back to Roadrunner', confirm: true },
            { onSuccess: () => ref.current?.close() },
          )
        }}
      >
        <div className="flex items-start gap-3">
          <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[10px] bg-warn-soft">
            <ShieldAlert className="h-[18px] w-[18px] text-warn-ink" aria-hidden />
          </span>
          <div className="min-w-0">
            <h2 id="fleet-title" className="text-[15px] font-semibold">
              {toGha ? 'Move the whole fleet to GitHub Actions?' : 'Return the fleet to Roadrunner?'}
            </h2>
            <p className="mt-1 text-[13px] text-pretty text-muted">
              {toGha
                ? 'Every Roadrunner-first repository falls back: its GitHub Actions deploy workflow is re-enabled exactly as recorded, Roadrunner deploys nothing, and a deploy already running finishes first. Nothing returns on its own until you switch back.'
                : 'Repositories the fleet switch moved return to Roadrunner as soon as their HEAD is deployed and no GitHub Actions deploy is running. Held ones and ones whose main CI is red stay on GitHub Actions and are listed.'}
            </p>
          </div>
        </div>
        <div className="rounded-md border border-border bg-surface-2 px-3 py-2 text-[12.5px]">
          {!plan ? (
            <span className="text-muted">{preview.isPending ? 'Checking what would change…' : 'No preview'}</span>
          ) : (
            <>
              <div>
                <b className="font-medium">{moving.length}</b> {moving.length === 1 ? 'repository' : 'repositories'}{' '}
                {toGha ? 'move to GitHub Actions' : 'return to Roadrunner'}
                {plan.plan.length > moving.length && (
                  <span className="text-muted"> · {plan.plan.length - moving.length} unchanged</span>
                )}
              </div>
              {plan.skipped.length > 0 && (
                <ul className="mt-1.5 max-h-28 overflow-auto text-warn-ink">
                  {plan.skipped.map((p) => (
                    <li key={p.repo} className="truncate" title={p.detail}>
                      Skipped {p.repo.split('/').pop()}: {p.detail}
                    </li>
                  ))}
                </ul>
              )}
              {plan.warnings.map((w) => (
                <p key={w} className="mt-1.5 text-warn-ink">
                  {w}
                </p>
              ))}
            </>
          )}
        </div>
        <label className="flex flex-col gap-1 text-[13px]">
          <span className="font-medium">Reason (logged){toGha ? '' : ', optional'}</span>
          <textarea
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            rows={2}
            maxLength={300}
            required={toGha}
            placeholder={toGha ? 'e.g. Woodpecker upgrade, 30 min' : 'e.g. upgrade done'}
            className="rounded-md border border-border bg-surface px-2.5 py-1.5 text-[13px] text-fg placeholder:text-subtle focus:border-border-strong focus:outline-none"
          />
        </label>
        <p className="text-[12px] text-muted">
          Recorded as <b className="font-medium text-fg">{user?.email ?? 'you'}</b> in the event log. For Roadrunner admins;
          also <code className="mono">gh rr mode {target} --all</code>.
        </p>
        {err && <p className="text-[13px] text-fail-ink">{err instanceof Error ? err.message : 'Change failed'}</p>}
        <div className="flex justify-end gap-2">
          <Button onClick={() => ref.current?.close()}>Cancel</Button>
          <button
            type="submit"
            disabled={!ok}
            className="inline-flex h-7 items-center rounded-md bg-brand px-3 text-[12px] font-medium text-white transition-colors hover:bg-brand/90 disabled:opacity-40"
          >
            {mut.isPending
              ? 'Applying…'
              : toGha
                ? `Confirm: ${moving.length} to GitHub Actions`
                : `Confirm: ${moving.length} back to Roadrunner`}
          </button>
        </div>
      </form>
    </dialog>
  )
}

function LaneDialog({
  data,
  target,
  onClose,
}: {
  data: LanesOut
  target: { repo: string; mode: LaneMode }
  onClose: () => void
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const { user } = useAuth()
  const [repo, setRepo] = useState(target.repo)
  const [reason, setReason] = useState('')
  const mut = useSetLane()
  useEffect(() => {
    const el = ref.current
    if (el && !el.open) el.showModal()
  }, [])
  const options = data.candidates.filter((c) => !c.blocked)
  const toFirst = target.mode === 'roadrunner_first'
  const ok = !!repo && reason.trim().length >= 3 && !mut.isPending
  const current = data.repos.find((r) => r.repo === target.repo)
  const title = !toFirst
    ? `Switch ${repo.split('/').pop()} back to GitHub Actions?`
    : target.repo && current?.mode === 'roadrunner_first'
      ? `Re-arm ${repo.split('/').pop()}?`
      : target.repo
        ? `Make ${repo.split('/').pop()} Roadrunner-first again?`
        : 'Make a repository Roadrunner-first?'
  const consequence = toFirst
    ? 'Roadrunner deploys every push to main; the watcher turns its deploy switch on and disables its GitHub Actions deploy workflow (restored exactly when switched back). GitHub Actions deploys only when Roadrunner does not.'
    : 'Its GitHub Actions deploy workflow is re-enabled (if it was active before) and the deploy switch follows the outage lane again.'
  return (
    <dialog
      ref={ref}
      onClose={onClose}
      aria-labelledby="lane-title"
      className="pop-in m-auto w-[min(32rem,calc(100vw-2rem))] rounded-xl border border-border bg-surface p-0 text-fg shadow-pop backdrop:bg-overlay"
    >
      <form
        method="dialog"
        className="flex flex-col gap-4 p-5"
        onSubmit={(e) => {
          e.preventDefault()
          if (!ok) return
          mut.mutate({ repo, mode: target.mode, reason: reason.trim() }, { onSuccess: () => ref.current?.close() })
        }}
      >
        <div className="flex items-start gap-3">
          <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[10px] bg-warn-soft">
            <ShieldAlert className="h-[18px] w-[18px] text-warn-ink" aria-hidden />
          </span>
          <div className="min-w-0">
            <h2 id="lane-title" className="text-[15px] font-semibold break-words">
              {title}
            </h2>
            <p className="mt-1 text-[13px] text-pretty text-muted">{consequence}</p>
          </div>
        </div>
        {!target.repo && (
          <label className="flex flex-col gap-1 text-[13px]">
            <span className="font-medium">Repository</span>
            <select
              value={repo}
              onChange={(e) => setRepo(e.target.value)}
              required
              className="h-8 rounded-md border border-border bg-surface px-2 text-[13px] text-fg focus:border-border-strong focus:outline-none"
            >
              <option value="">Choose a watched repository…</option>
              {options.map((c) => (
                <option key={c.repo} value={c.repo}>
                  {c.repo.split('/').pop()}
                </option>
              ))}
            </select>
          </label>
        )}
        <label className="flex flex-col gap-1 text-[13px]">
          <span className="font-medium">Reason (logged)</span>
          <textarea
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            rows={2}
            maxLength={300}
            required
            placeholder={toFirst ? 'e.g. canary wave 2' : 'e.g. Roadrunner deploys of this app keep failing'}
            className="rounded-md border border-border bg-surface px-2.5 py-1.5 text-[13px] text-fg placeholder:text-subtle focus:border-border-strong focus:outline-none"
          />
        </label>
        <p className="text-[12px] text-muted">
          Recorded as <b className="font-medium text-fg">{user?.email ?? 'you'}</b> in the event log. Applied within seconds.
        </p>
        {mut.error && (
          <p className="text-[13px] text-fail-ink">{mut.error instanceof Error ? mut.error.message : 'Change failed'}</p>
        )}
        <div className="flex justify-end gap-2">
          <Button onClick={() => ref.current?.close()}>Cancel</Button>
          <button
            type="submit"
            disabled={!ok}
            className="inline-flex h-7 items-center rounded-md bg-brand px-3 text-[12px] font-medium text-white transition-colors hover:bg-brand/90 disabled:opacity-40"
          >
            {mut.isPending ? 'Applying…' : toFirst ? 'Confirm: Roadrunner-first' : 'Confirm: GitHub Actions-first'}
          </button>
        </div>
      </form>
    </dialog>
  )
}

/** Repos onboarded as Roadrunner-primary: Roadrunner deploys every push; the watcher only checks HEAD got it. */
function RoadrunnerPrimaryPanel({ now }: { now: number }) {
  const { data } = useRoadrunnerRepos()
  if (!data?.length) return null
  const primary = data.filter((r) => r.mode === 'primary')
  return (
    <Panel title="Roadrunner-primary" aside={<span>{primary.length} repositories</span>}>
      <ul className="divide-y divide-row">
        {data.map((r) => (
          <PrimaryRow key={r.repo} r={r} now={now} />
        ))}
      </ul>
      <p className="rounded-b-[10px] border-t border-border bg-surface-2 px-4 py-2.5 text-[12px] text-pretty text-muted">
        Roadrunner builds and deploys every push to main; GitHub Actions keeps only a manual emergency deploy. A HEAD
        without a deploy after 20 min is an alert, never a hand-off.
      </p>
    </Panel>
  )
}

function PrimaryRow({ r, now }: { r: RoadrunnerRepo; now: number }) {
  const c = r.last_check
  const v =
    r.mode === 'ci'
      ? { label: 'CI only', tone: 'idle' as const }
      : (PRIMARY_VERDICT[c.verdict ?? ''] ?? { label: 'Not checked', tone: 'off' as const })
  const name = r.repo.split('/').pop()
  return (
    <li className="flex min-w-0 items-center gap-3 px-4 py-2.5 text-[12.5px]" title={c.detail ?? r.repo}>
      <RepoGlyph repo={r.repo} size="sm" />
      <span className="min-w-0 flex-1 truncate">
        {r.woodpecker_repo_id ? (
          <Link className="font-medium text-fg hover:underline" to={`/repos/${r.woodpecker_repo_id}`}>
            {name}
          </Link>
        ) : (
          <span className="font-medium text-fg">{name}</span>
        )}
        {c.sha && <span className="mono ml-2 text-muted">{shortSha(c.sha)}</span>}
        {c.at && (
          <span className="ml-2 text-subtle">
            <Time iso={c.at} now={now} />
          </span>
        )}
      </span>
      <span
        className={cn(
          'shrink-0 rounded-[5px] px-1.5 text-[11.5px] leading-5 font-medium',
          TONES[v.tone].ink,
          TONES[v.tone].chip,
        )}
      >
        {v.label}
      </span>
    </li>
  )
}

// ---------------------------------------------------------------- timeline

const RANGES = [
  { hours: 6, label: '6 h' },
  { hours: 24, label: '24 h' },
  { hours: 24 * 7, label: '7 d' },
]

const TRACK_ROWS: { key: string; label: string; pick: (s: OutageSample) => SegState }[] = [
  { key: 'lane', label: 'Lane', pick: (s) => (s.effective ? 'on' : 'off') },
  { key: 'sample', label: 'Sample', pick: (s) => (s.bad ? 'bad' : 'ok') },
  { key: 'gh_component', label: 'Actions component', pick: (s) => s.states.gh_component ?? 'unknown' },
  { key: 'gh_incident', label: 'Actions incident', pick: (s) => s.states.gh_incident ?? 'unknown' },
  { key: 'probe_missing_run', label: 'Missing deploy run', pick: (s) => s.states.probe_missing_run ?? 'unknown' },
  { key: 'probe_stuck_queued', label: 'Stuck in queue', pick: (s) => s.states.probe_stuck_queued ?? 'unknown' },
]

const MARK_KINDS = new Set(['trip', 'clear', 'override', 'failsafe_on', 'failsafe_off', 'failsafe_deployed'])

function TimelinePanel({ now }: { now: number }) {
  const [hours, setHours] = useState(6)
  const { data, isLoading } = useOutageTimeline(hours)
  return (
    <Panel
      title="Timeline"
      aside={
        <Segmented
          label="Time range"
          value={hours}
          onChange={setHours}
          options={RANGES.map((r) => ({ value: r.hours, label: r.label }))}
        />
      }
    >
      {isLoading && !data ? <Skeleton className="m-4 h-40" /> : data && <Timeline data={data} now={now} />}
    </Panel>
  )
}

function Timeline({ data, now }: { data: OutageTimeline; now: number }) {
  const since = Date.parse(data.since)
  const until = Math.max(Date.parse(data.until), Math.min(now, Date.parse(data.until) + 120_000))
  const rows = useMemo(
    () => TRACK_ROWS.map((r) => ({ ...r, segs: segments(data.samples, r.pick, since, until) })),
    [data.samples, since, until],
  )
  const marks = data.events.filter((e) => MARK_KINDS.has(e.kind))
  const bad = data.samples.filter((s) => s.bad).length
  const onMin = data.samples.filter((s) => s.effective).length
  const spanH = (until - since) / 3_600_000
  const ticks = [0, 0.25, 0.5, 0.75, 1]

  return (
    <div className="px-4 pt-3 pb-4">
      <p className="mb-3 text-[13px] text-muted">
        Last {spanH >= 48 ? `${Math.round(spanH / 24)} days` : `${Math.round(spanH)} hours`}: {data.samples.length}{' '}
        samples, {bad} bad, failsafe on for {minutes(onMin)}, {marks.length} lane events.
      </p>
      <svg width="0" height="0" className="absolute" aria-hidden>
        <defs>
          <pattern id="outage-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
            <rect width="6" height="6" fill="var(--surface-2)" />
            <line x1="0" y1="0" x2="0" y2="6" stroke="var(--border-strong)" strokeWidth="2" />
          </pattern>
        </defs>
      </svg>
      <div className="flex flex-col gap-1.5">
        {rows.map((r) => (
          <div key={r.key} className="grid grid-cols-[minmax(0,8.5rem)_minmax(0,1fr)] items-center gap-3 max-sm:grid-cols-1 max-sm:gap-0.5">
            <span className={cn('truncate text-[12px]', r.key === 'lane' ? 'font-medium text-fg' : 'text-muted')}>
              {r.label}
            </span>
            <svg
              viewBox="0 0 1000 10"
              preserveAspectRatio="none"
              className={cn('block w-full rounded-[3px]', r.key === 'lane' ? 'h-4' : 'h-2.5')}
              role="img"
              aria-label={`${r.label}: ${summarise(r.segs)}`}
            >
              <rect x="0" y="0" width="1000" height="10" fill="var(--track)" />
              {r.segs.map((g) => (
                <rect
                  key={`${g.start}-${g.state}`}
                  x={pctOf(g.start, since, until) * 10}
                  y="0"
                  width={Math.max(0.6, (pctOf(g.end, since, until) - pctOf(g.start, since, until)) * 10)}
                  height="10"
                  fill={FILL[g.state]}
                >
                  <title>
                    {SEG_TEXT[g.state]}: {formatAbsolute(new Date(g.start).toISOString())} →{' '}
                    {formatAbsolute(new Date(g.end).toISOString())}
                  </title>
                </rect>
              ))}
              {marks.map((e) => (
                <line
                  key={e.id}
                  x1={pctOf(Date.parse(e.at), since, until) * 10}
                  x2={pctOf(Date.parse(e.at), since, until) * 10}
                  y1="0"
                  y2="10"
                  stroke="var(--fg)"
                  strokeWidth="1.5"
                  vectorEffect="non-scaling-stroke"
                  opacity="0.5"
                />
              ))}
            </svg>
          </div>
        ))}
        <div className="grid grid-cols-[minmax(0,8.5rem)_minmax(0,1fr)] gap-3 max-sm:grid-cols-1">
          <span />
          <div className="relative h-4 text-[11px] text-subtle">
            {ticks.map((f) => (
              <span
                key={f}
                className={cn(
                  'tabular absolute top-0 whitespace-nowrap',
                  f === 0 ? 'left-0' : f === 1 ? 'right-0' : '-translate-x-1/2',
                  (f === 0.25 || f === 0.75) && 'max-md:hidden',
                )}
                style={f > 0 && f < 1 ? { left: `${f * 100}%` } : undefined}
              >
                {f === 1 ? 'now' : tickText(until - (1 - f) * (until - since), spanH)}
              </span>
            ))}
          </div>
        </div>
      </div>
      <Legend />
      {data.samples.length === 0 && (
        <p className="mt-3 text-[13px] text-muted">No samples in this range yet, the watcher ticks once a minute.</p>
      )}
    </div>
  )
}

function summarise(segs: { state: SegState; start: number; end: number }[]): string {
  const total: Partial<Record<SegState, number>> = {}
  for (const g of segs) total[g.state] = (total[g.state] ?? 0) + (g.end - g.start)
  return Object.entries(total)
    .map(([k, v]) => `${SEG_TEXT[k as SegState]} ${minutes(Math.round((v ?? 0) / 60_000))}`)
    .join(', ')
}

function tickText(t: number, spanH: number): string {
  const d = new Date(t)
  return spanH > 48
    ? d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
    : d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })
}

function Legend() {
  const items: { fill: string; label: string; border?: boolean }[] = [
    { fill: FILL.off, label: 'OK / GitHub Actions in control' },
    { fill: FILL.bad, label: 'Bad' },
    { fill: FILL.on, label: 'Roadrunner in control' },
    { fill: 'url(#outage-hatch)', label: 'Unknown' },
    { fill: 'transparent', label: 'No samples', border: true },
  ]
  return (
    <ul className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-[12px] text-muted">
      {items.map((i) => (
        <li key={i.label} className="inline-flex items-center gap-1.5">
          <svg width="14" height="10" aria-hidden>
            <rect
              width="14"
              height="10"
              rx="2"
              fill={i.fill}
              stroke={i.border ? 'var(--border-strong)' : 'none'}
              strokeDasharray={i.border ? '2 2' : undefined}
            />
          </svg>
          {i.label}
        </li>
      ))}
      <li className="inline-flex items-center gap-1.5">
        <svg width="10" height="10" aria-hidden>
          <line x1="5" x2="5" y1="0" y2="10" stroke="var(--fg)" strokeWidth="1.5" opacity="0.5" />
        </svg>
        Trip, clear, override or Roadrunner deploy (see log)
      </li>
    </ul>
  )
}

// ---------------------------------------------------------------- events

function EventsPanel({ events, now }: { events: OutageEvent[]; now: number }) {
  return (
    <Panel title="Event log" aside={<span>latest {events.length}</span>}>
      {events.length === 0 ? (
        <Empty>No events yet.</Empty>
      ) : (
        <ol className="divide-y divide-row">
          {events.map((e) => (
            <li
              key={e.id}
              className="grid grid-cols-[minmax(0,7rem)_minmax(0,10rem)_minmax(0,1fr)] gap-x-4 gap-y-1 px-4 py-2.5 text-[13px] max-md:grid-cols-[minmax(0,7rem)_minmax(0,1fr)]"
            >
              <span className="text-muted">
                <Time iso={e.at} now={now} />
              </span>
              <span>
                <span className={cn('inline-flex items-center gap-1.5', TONES[eventTone(e.kind)].ink)}>
                  <StatusIcon tone={eventTone(e.kind)} className="h-3.5 w-3.5" title={eventLabel(e.kind)} />
                  {eventLabel(e.kind)}
                </span>
              </span>
              <div className="min-w-0 break-words text-fg max-md:col-span-2">
                {e.message}
                <div className="mt-0.5 text-[12px] text-muted">
                  {e.actor}
                  {e.repo && <> · {e.repo}</>}
                  {e.sha && <> @ <span className="mono text-[11.5px]">{shortSha(e.sha)}</span></>}
                  {e.notify && e.notify !== 'disabled' && <> · Slack {e.notify.replace('_', ' ')}</>}
                </div>
              </div>
            </li>
          ))}
        </ol>
      )}
    </Panel>
  )
}

// ---------------------------------------------------------------- backtest

function BacktestPanel() {
  const { data } = useBacktest()
  if (!data) return <Skeleton className="h-64 w-full" />
  return <Backtest data={data} />
}

function Backtest({ data }: { data: BacktestOut }) {
  const s = data.summary
  const kinds = data.negatives.reduce<Record<string, number>>((acc, n) => {
    acc[n.kind] = (acc[n.kind] ?? 0) + 1
    return acc
  }, {})
  const start = utcDay(data.window.start)
  const end = utcDay(data.window.end)
  return (
    <Panel
      title="Backtest, 90 days of GitHub incidents"
      aside={
        <span>
          {start} – {end} (UTC), replayed every {data.window.tick_seconds} s
        </span>
      }
    >
      <div className="grid grid-cols-2 gap-px border-b border-border bg-border md:grid-cols-4">
        <Stat
          className={STAT}
          label="Actions outages caught"
          value={`${s.actions_outages_tripped} / ${s.actions_outages}`}
          hint={s.missed.length ? `missed: ${s.missed.join(', ')}` : 'none missed'}
        />
        <Stat
          className={STAT}
          label="Time to trip"
          value={minutes(s.median_trip_delay_min)}
          hint={`median; max ${minutes(s.max_trip_delay_min)} after GitHub marked Actions`}
        />
        <Stat
          className={STAT}
          label="Non-Actions incidents tripped"
          value={`${s.non_actions_incidents_tripped} / ${s.non_actions_incidents}`}
          hint="Copilot, Webhooks, Pages, API…"
        />
        <Stat
          className={STAT}
          label="False-positive trips"
          value={s.false_positive_trips}
          hint={`${s.trips} trips in total, ${s.drill_trips} from our own drill`}
        />
      </div>
      <BacktestLegend />
      <ol className="mt-1 divide-y divide-row">
        {data.incidents.map((inc) => (
          <BacktestRow key={inc.id} inc={inc} />
        ))}
      </ol>
      <details className="border-t border-border px-4 py-3 text-[13px]">
        <summary className="cursor-pointer text-fg-2 hover:text-fg">
          {s.non_actions_incidents} non-Actions incidents in the window, {s.non_actions_incidents_tripped} tripped (
          {Object.entries(kinds)
            .map(([k, n]) => `${n} ${k}`)
            .join(', ')}
          )
        </summary>
        <ul className="mt-2 grid gap-x-6 gap-y-1 md:grid-cols-2">
          {data.negatives.map((n) => (
            <li key={n.id} className="flex min-w-0 items-baseline gap-2">
              <StatusIcon tone={n.tripped ? 'fail' : 'ok'} className="h-3.5 w-3.5 self-center" quietOk />
              <span className="tabular shrink-0 text-muted">{utcDay(n.created_at)}</span>
              <ExtLink href={`https://www.githubstatus.com/incidents/${n.id}`} className="min-w-0 truncate">
                <span className="truncate">{n.name}</span>
              </ExtLink>
              <span className="shrink-0 text-[12px] text-muted">{n.kind}</span>
            </li>
          ))}
        </ul>
      </details>
      <p className="rounded-b-[10px] border-t border-border bg-surface-2 px-4 py-2.5 text-[12px] text-pretty text-muted">
        Replays every githubstatus.com update since {start} plus web-app's own Actions history through the same
        rules the live watcher runs (trip after {data.config.trip_samples} bad samples, clear after{' '}
        {data.config.clear_after_min} min healthy). Fixtures and labels live in the console's backend tests; the tests fail if this
        drifts or a false positive appears.
      </p>
    </Panel>
  )
}

const STAT = 'bg-surface px-4 py-3.5'

function utcDay(iso: string): string {
  return new Date(iso).toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' })
}

function BacktestLegend() {
  return (
    <ul className="flex flex-wrap gap-x-4 gap-y-1 px-4 pt-3 text-[12px] text-muted">
      <li className="inline-flex items-center gap-1.5">
        <span className="inline-block h-2 w-4 rounded-sm bg-track-strong" aria-hidden /> GitHub incident open
      </li>
      <li className="inline-flex items-center gap-1.5">
        <span className="inline-block h-2 w-4 rounded-sm bg-bar" aria-hidden /> Actions component impaired
      </li>
      <li className="inline-flex items-center gap-1.5">
        <span className="inline-block h-2 w-4 rounded-sm bg-warn" aria-hidden /> Failsafe on (watcher replay)
      </li>
    </ul>
  )
}

function BacktestRow({ inc }: { inc: BacktestIncident }) {
  const b = backtestBars(inc)
  const date = utcDay(inc.created_at)
  const retro = inc.note === 'retroactive'
  const recovery = inc.component_impact ? 'Actions recovered' : 'GitHub resolved'
  const clearMin = inc.clear_after_recovery_min
  const clearText =
    clearMin == null
      ? '-'
      : clearMin >= 0
        ? `${minutes(clearMin)} after ${recovery}`
        : `${minutes(-clearMin)} before ${recovery} (GitHub posted a fix)`
  return (
    <li className="grid gap-x-6 gap-y-2 px-4 py-3 lg:grid-cols-[minmax(0,22rem)_minmax(0,1fr)]">
      <div className="min-w-0">
        <div className="flex min-w-0 items-baseline gap-2">
          <span className="tabular shrink-0 text-[12px] text-muted">{date}</span>
          <ExtLink href={inc.url} className="min-w-0 text-[13px] font-medium">
            <span className="break-words">{inc.name}</span>
          </ExtLink>
        </div>
        <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-[12px] text-muted">
          {inc.label === 'other_actions' && <span>Actions-related</span>}
          <span>impact {inc.impact}</span>
          {inc.tripped ? (
            <>
              <span>
                trip <b className="font-medium text-fg">+{minutes(inc.trip_delay_min)}</b>
              </span>
              <span>clear {clearText}</span>
              <span>on {minutes(inc.on_minutes)}</span>
            </>
          ) : (
            <span className={retro ? '' : 'text-fail-ink'}>
              {retro ? 'posted retroactively, undetectable live' : 'not tripped'}
            </span>
          )}
        </div>
      </div>
      <div className="flex min-w-0 flex-col justify-center gap-1" aria-hidden={!inc.tripped}>
        <div className="relative h-2.5 rounded-[3px] bg-track">
          <span
            className="absolute inset-y-0 rounded-[3px] bg-track-strong"
            style={{ left: `${b.incident.left}%`, width: `${Math.max(0.5, b.incident.right - b.incident.left)}%` }}
            title={`Incident open ${formatAbsolute(inc.created_at)} → ${formatAbsolute(inc.resolved_at)}`}
          />
          {inc.component_impact && (
            <span
              className="absolute inset-y-0 rounded-[3px] bg-bar"
              style={{ left: `${b.impact.left}%`, width: `${Math.max(0.5, b.impact.right - b.impact.left)}%` }}
              title={`Actions impaired ${formatAbsolute(inc.component_impact[0])} → ${formatAbsolute(inc.component_impact[1])}`}
            />
          )}
        </div>
        <div className="relative h-1.5 rounded-[3px] bg-track">
          {b.on && (
            <span
              className="absolute inset-y-0 rounded-sm bg-warn"
              style={{ left: `${b.on.left}%`, width: `${Math.max(0.5, b.on.right - b.on.left)}%` }}
              title={`Failsafe on ${formatAbsolute(inc.trip_at)} → ${formatAbsolute(inc.clear_at)}`}
            />
          )}
        </div>
      </div>
    </li>
  )
}
