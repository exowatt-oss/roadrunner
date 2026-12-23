import type { BacktestIncident, OutageMode, OutageSample, SignalState } from '@/api/types'
import type { Tone } from '@/lib/status'

export type SegState = SignalState | 'on' | 'off' | 'gap'

export interface Segment {
  start: number // epoch ms
  end: number
  state: SegState
}

/** Longest silence still drawn as continuous data (the watcher ticks every 60 s). */
export const GAP_MS = 3 * 60_000
const TICK_MS = 60_000

/**
 * Run-length encode one timeline row. Each sample covers [at, next.at) (the last
 * one a single tick); silences longer than GAP_MS become an explicit 'gap'
 * segment so a stopped watcher never looks like "healthy".
 */
export function segments(
  samples: OutageSample[],
  pick: (s: OutageSample) => SegState,
  since: number,
  until: number,
): Segment[] {
  const out: Segment[] = []
  const push = (start: number, end: number, state: SegState) => {
    const s = Math.max(start, since)
    const e = Math.min(end, until)
    if (e <= s) return
    const last = out[out.length - 1]
    if (last && last.state === state && last.end >= s) last.end = e
    else out.push({ start: s, end: e, state })
  }
  let prevEnd = since
  samples.forEach((sm, i) => {
    const t = Date.parse(sm.at)
    if (t - prevEnd > GAP_MS) push(prevEnd, t, 'gap')
    const next = i + 1 < samples.length ? Date.parse(samples[i + 1].at) : t + TICK_MS
    const end = next - t > GAP_MS ? t + TICK_MS : next
    push(t, end, pick(sm))
    prevEnd = end
  })
  if (until - prevEnd > GAP_MS) push(prevEnd, until, 'gap')
  return out
}

export function pctOf(t: number, since: number, until: number): number {
  return Math.min(100, Math.max(0, ((t - since) / (until - since)) * 100))
}

export const MODE_LABEL: Record<OutageMode, string> = {
  auto: 'Auto',
  force_on: 'Forced on',
  force_off: 'Forced off',
  force_on_outage: 'Outage drill',
}

const EVENT_TONE: Record<string, Tone> = {
  trip: 'warn',
  clear: 'ok',
  failsafe_on: 'warn',
  failsafe_off: 'ok',
  override: 'run',
  secret_set: 'idle',
  pipeline_created: 'run',
  gha_cancelled: 'skip',
  guard_cancelled: 'skip',
  failsafe_deployed: 'ok',
  failsafe_failed: 'fail',
  roadrunner_onboarded: 'run',
  roadrunner_offboarded: 'idle',
  roadrunner_auto_failed: 'warn',
  roadrunner_auto_waiting: 'wait',
  roadrunner_auto_skipped: 'skip',
  roadrunner_missing_deploy: 'warn',
  roadrunner_deploy_failed: 'fail',
  roadrunner_deploy_stuck: 'warn',
  override_expired: 'warn',
  repo_renamed: 'warn',
  gha_workflows_baseline: 'idle',
  gha_workflows_disabled: 'warn',
  gha_workflow_restored: 'ok',
  gha_workflows_restored: 'ok',
  lane_mode: 'run',
  lane_pinned: 'idle',
  lane_workflow_disabled: 'idle',
  lane_workflow_enabled: 'warn',
  lane_restored: 'ok',
  lane_drill: 'run',
  lane_gha_dispatched: 'warn',
  roadrunner_fallback: 'warn',
  roadrunner_fallback_held: 'fail',
  roadrunner_resumed: 'ok',
  roadrunner_down: 'fail',
  roadrunner_up: 'ok',
  fleet_mode: 'run',
  roadrunner_fleet_fallback: 'warn',
  roadrunner_outage_fallback: 'warn',
  lane_fleet_skipped: 'fail',
  apps_platform_down: 'fail',
  apps_platform_up: 'ok',
  error: 'fail',
}

const EVENT_LABEL: Record<string, string> = {
  trip: 'Tripped',
  clear: 'Cleared',
  failsafe_on: 'Failsafe on',
  failsafe_off: 'Failsafe off',
  override: 'Override',
  secret_set: 'Switch set',
  pipeline_created: 'Pipeline',
  gha_cancelled: 'GHA run cancelled',
  guard_cancelled: 'Guard cancel',
  failsafe_deployed: 'Roadrunner deployed',
  failsafe_failed: 'Roadrunner failed',
  roadrunner_onboarded: 'Onboarded',
  roadrunner_offboarded: 'Offboarded',
  roadrunner_auto_failed: 'Onboarding refused',
  roadrunner_auto_waiting: 'Waiting for setup',
  roadrunner_auto_skipped: 'Not onboarded',
  roadrunner_missing_deploy: 'No deploy',
  roadrunner_deploy_failed: 'Deploy failed',
  roadrunner_deploy_stuck: 'Deploy stuck',
  override_expired: 'Override expired',
  repo_renamed: 'Repo renamed',
  gha_workflows_baseline: 'Workflows recorded',
  gha_workflows_disabled: 'Workflows disabled',
  gha_workflow_restored: 'Workflow re-enabled',
  gha_workflows_restored: 'Workflows re-enabled',
  lane_mode: 'Lane set',
  lane_pinned: 'Workflow pinned',
  lane_workflow_disabled: 'GHA deploy off',
  lane_workflow_enabled: 'GHA deploy on',
  lane_restored: 'GHA restored',
  lane_drill: 'Failure drill',
  lane_gha_dispatched: 'GHA dispatched',
  roadrunner_fallback: 'Fallback to GHA',
  roadrunner_fallback_held: 'Held on GHA',
  roadrunner_resumed: 'Back on Roadrunner',
  roadrunner_down: 'Roadrunner down',
  roadrunner_up: 'Roadrunner up',
  fleet_mode: 'Fleet switch',
  roadrunner_fleet_fallback: 'Fleet to GHA',
  roadrunner_outage_fallback: 'Failover to GHA',
  lane_fleet_skipped: 'Not re-armed',
  apps_platform_down: 'Apps platform down',
  apps_platform_up: 'Apps platform up',
  error: 'Error',
}

/** Roadrunner-primary HEAD verdicts (app.watcher.rules.primary_verdict). */
export const PRIMARY_VERDICT: Record<string, { label: string; tone: Tone }> = {
  deployed: { label: 'Deployed', tone: 'ok' },
  deployed_gha: { label: 'Emergency deploy', tone: 'ok' },
  skipped: { label: 'Skip CI', tone: 'skip' },
  deploying: { label: 'Deploying', tone: 'run' },
  waiting: { label: 'Waiting', tone: 'wait' },
  missing: { label: 'No deploy', tone: 'warn' },
  failed: { label: 'Failed', tone: 'fail' },
  stuck: { label: 'Stuck', tone: 'warn' },
}

export function eventTone(kind: string): Tone {
  return EVENT_TONE[kind] ?? 'idle'
}

export function eventLabel(kind: string): string {
  return EVENT_LABEL[kind] ?? kind
}

/** Time span + bar positions (percent) for one backtest row. */
export function backtestBars(inc: BacktestIncident) {
  const impactStart = Date.parse(inc.component_impact?.[0] ?? inc.created_at)
  const impactEnd = Date.parse(inc.component_impact?.[1] ?? inc.resolved_at ?? inc.created_at)
  const resolved = inc.resolved_at ? Date.parse(inc.resolved_at) : impactEnd
  const trip = inc.trip_at ? Date.parse(inc.trip_at) : null
  const clear = inc.clear_at ? Date.parse(inc.clear_at) : null
  const lo = Math.min(Date.parse(inc.created_at), impactStart, trip ?? Infinity)
  const hi = Math.max(resolved, impactEnd, clear ?? -Infinity)
  const pad = Math.max((hi - lo) * 0.04, 60_000)
  const since = lo - pad
  const until = hi + pad
  const at = (t: number) => pctOf(t, since, until)
  return {
    since,
    until,
    incident: { left: at(Date.parse(inc.created_at)), right: at(resolved) },
    impact: { left: at(impactStart), right: at(impactEnd) },
    on: trip ? { left: at(trip), right: at(clear ?? until) } : null,
  }
}

export function minutes(m: number | null | undefined): string {
  if (m == null) return '-'
  if (Math.abs(m) < 120) return `${m.toFixed(m % 1 ? 1 : 0)} min`
  const h = Math.floor(m / 60)
  return `${h} h ${Math.round(m - h * 60)} min`
}
