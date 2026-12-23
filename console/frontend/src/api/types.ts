// Browser-facing contract, mirrors backend/src/app/schemas.py.

export type UpstreamState = 'connected' | 'error' | 'unconfigured' | 'demo'

export interface User {
  email: string
  name?: string | null
  picture?: string | null
  admin?: boolean
  auth_mode?: 'none' | 'forwarded' | string
}

export interface UpstreamStatus {
  key: string
  label: string
  state: UpstreamState
  detail?: string | null
  latency_ms?: number | null
  checked_at: string
  env_hint: string[]
}

export interface Problem {
  upstream: string
  reason: 'unconfigured' | 'unreachable' | 'auth' | 'http' | 'invalid' | string
  detail: string
}

// ------------------------------------------------------------- pipelines

export interface PipelineSummary {
  repo_id: number
  repo: string
  number: number
  status: string
  event?: string | null
  /** Target branch for pull requests, else the pushed branch. */
  branch?: string | null
  ref?: string | null
  /** Pull-request pipelines only. */
  pr_number?: number | null
  source_branch?: string | null
  commit?: string | null
  message?: string | null
  author?: string | null
  author_avatar?: string | null
  created?: string | null
  started?: string | null
  finished?: string | null
  duration_s?: number | null
  forge_url?: string | null
  commit_url?: string | null
  woodpecker_url?: string | null
  /** How the run started (backend app.services.runkind). */
  trigger?: Trigger | null
  /** What the run did, the badge every list shows. */
  kind?: RunKind | null
  /** Collector verdicts once the run finished (null without history). */
  deploy_outcome?: DeployOutcome | null
  ci_state?: 'cold' | 'warm' | 'cached' | 'ran' | null
  queue_s?: number | null
  ci_s?: number | null
  deploy_s?: number | null
}

export type Trigger = 'webhook' | 'watcher' | 'reconcile' | 'manual' | 'cron' | 'deployment'
export type RunKind = 'first_deploy' | 'deploy' | 'watcher' | 'reconcile' | 'manual' | 'cron' | 'pr' | 'push' | 'tag'
export type DeployOutcome = 'deployed' | 'skipped' | 'off' | 'failed' | 'unknown'
export type DeployTarget = 'provisioning' | 'ecr-ssm' | 'ecr-ecs' | 'cdk' | 'compose'

export interface RepoSummary {
  id: number
  full_name: string
  owner?: string | null
  name?: string | null
  forge_url?: string | null
  active: boolean
  last_pipeline?: PipelineSummary | null
  target?: DeployTarget | null
  deploy_workflows?: string[]
  watched?: boolean
}

export interface Step {
  id: number
  pid?: number | null
  ppid?: number | null
  name: string
  state: string
  type?: string | null
  exit_code?: number | null
  error?: string | null
  started?: string | null
  finished?: string | null
  duration_s?: number | null
}

export interface Workflow {
  id: number
  pid?: number | null
  name: string
  state: string
  error?: string | null
  started?: string | null
  finished?: string | null
  duration_s?: number | null
  agent_id?: number | null
  steps: Step[]
}

export interface PipelineDetail extends PipelineSummary {
  workflows: Workflow[]
  errors: string[]
}

export interface ReposOut {
  upstream: UpstreamStatus
  problem?: Problem | null
  repos: RepoSummary[]
}

export interface PipelinesOut {
  upstream: UpstreamStatus
  problem?: Problem | null
  repo?: RepoSummary | null
  pipelines: PipelineSummary[]
  page: number
  has_more: boolean
}

export interface PipelineOut {
  upstream: UpstreamStatus
  problem?: Problem | null
  repo?: RepoSummary | null
  pipeline?: PipelineDetail | null
}

export interface LogLine {
  line: number
  time?: number | null
  text: string
  type?: number | null
}

export interface StepLogsOut {
  problem?: Problem | null
  lines: LogLine[]
  truncated: boolean
}

export interface QueueOut {
  available: boolean
  pending: number
  waiting_on_deps: number
  running: number
  workers: number
  paused: boolean
  agents_online?: number | null
  agents_total?: number | null
}

// ------------------------------------------------------------- traces

export interface TraceSummary {
  trace_id: string
  root_name?: string | null
  service?: string | null
  /** `woodpecker.pipeline` resource attribute, when stamped. */
  pipeline?: string | null
  start?: string | null
  duration_ms?: number | null
  span_count?: number | null
}

export interface SpanEvent {
  name: string
  offset_ms: number
  attributes: Record<string, string>
}

export interface Span {
  span_id: string
  parent_id?: string | null
  name: string
  /** Dagger call arguments (`["npm", "ci"]`), decoded server-side. */
  call?: string | null
  service?: string | null
  offset_ms: number
  duration_ms: number
  status: 'ok' | 'error' | 'unset'
  status_message?: string | null
  cached: boolean
  internal: boolean
  passthrough: boolean
  encapsulate: boolean
  encapsulated: boolean
  canceled: boolean
  message?: string | null
  attributes: Record<string, string>
  events: SpanEvent[]
}

export interface Trace {
  trace_id: string
  start: string
  duration_ms: number
  services: string[]
  resource: Record<string, string>
  spans: Span[]
  truncated: boolean
}

export interface TraceSearchOut {
  upstream: UpstreamStatus
  problem?: Problem | null
  query?: string | null
  traces: TraceSummary[]
}

export interface TraceOut {
  upstream: UpstreamStatus
  problem?: Problem | null
  trace?: Trace | null
}

export interface SpanLog {
  span_id?: string | null
  offset_ms?: number | null
  stream?: string | null
  text: string
}

export interface TraceLogsOut {
  upstream: UpstreamStatus
  problem?: Problem | null
  logs: SpanLog[]
  truncated: boolean
}

// ------------------------------------------------------------- overview

export type LaneState = 'healthy' | 'busy' | 'degraded' | 'down' | 'unconfigured'

export interface LaneHealth {
  key: 'pipelines'
  state: LaneState
  headline: string
  detail?: string | null
}

export interface Activity {
  lane: 'pipelines'
  title: string
  repo?: string | null
  status: string
  branch?: string | null
  commit?: string | null
  started?: string | null
  finished?: string | null
  duration_s?: number | null
  route?: string | null
  external_url?: string | null
}

export interface PipelinesSummary {
  repos_active: number
  running: number
  pending: number
  recent_success: number
  recent_failed: number
  recent_total: number
}

export interface OverviewOut {
  upstreams: UpstreamStatus[]
  lanes: LaneHealth[]
  pipelines?: PipelinesSummary | null
  queue?: QueueOut | null
  activity: Activity[]
  generated_at: string
}

// ---------------------------------------------------------------- Outage Monitor

export type OutageMode = 'auto' | 'force_on' | 'force_off' | 'force_on_outage'
export type SignalState = 'ok' | 'bad' | 'unknown'

export interface OutageSignal {
  key: string
  label: string
  state: SignalState
  detail: string
}

export interface OutageRepo {
  repo: string
  deploy_workflow: string
  secret: string | null
  secret_applied_at: string | null
  /** Default deploy lane (watch_repo_lanes); roadrunner_first repos are always switched on. */
  lane_mode?: LaneMode
  /** roadrunner_first only: where it deploys right now. */
  lane?: 'roadrunner' | 'github-actions' | null
}

export type LaneMode = 'gha_first' | 'roadrunner_first'

/** A watched repo's lane setting (GET /api/roadrunner/lanes). */
export interface RepoLane {
  repo: string
  mode: LaneMode
  lane: 'roadrunner' | 'github-actions' | null
  reason: string | null
  updated_by: string
  updated_at: string
  armed_at: string | null
  fallback_since: string | null
  fallback_sha: string | null
  fallback_reason: string | null
  /** Why it is on GitHub Actions: repo (its own deploy) | outage | fleet | fleet_ci_red. */
  fallback_cause?: string | null
  held: boolean
  drill_until: string | null
  drill_by: string | null
  drill_kind?: string | null
  last_check: { sha?: string; verdict?: string; detail?: string; at?: string; lane?: string }
  switch: string | null
  workflows: { workflow: string; baseline_state: string; state: string | null; last_error: string | null }[]
}

/** Fleet-wide deploy mode (watch_fleet; POST /api/roadrunner/mode scope=all). */
export interface FleetMode {
  mode: 'roadrunner' | 'gha'
  reason?: string | null
  updated_by?: string | null
  updated_at?: string | null
}

export interface LanesOut {
  fleet?: FleetMode
  health: {
    down: boolean
    detail: string | null
    checked_at: string | null
    changed_at: string | null
    bad_streak: number
    good_streak: number
    bad_since?: string | null
    platform_down?: boolean
    platform_detail?: string | null
    platform_checked_at?: string | null
  }
  thresholds: {
    fallback_minutes: number
    stuck_minutes: number
    resume_minutes: number
    hold_after: number
    down_minutes?: number
    down_samples: number
    up_samples: number
    drill_max_minutes: number
  }
  repos: RepoLane[]
  candidates: { repo: string; deploy_workflows: string[]; blocked: string | null }[]
}

/** Deploy-workflow ledger row (watch_gha_workflows). Only baseline 'active' is ever re-enabled. */
export interface OutageWorkflow {
  repo: string
  workflow: string
  phase: 'window' | 'restore' | 'done' | 'pinned'
  baseline_state: string
  baseline_at: string
  state: string | null
  state_at: string | null
  disabled_by: 'agent' | 'watcher' | null
  disabled_at: string | null
  restored_at: string | null
  last_error: string | null
}

export interface OutageEvent {
  id: number
  at: string
  kind: string
  actor: string
  repo: string | null
  sha: string | null
  message: string
  notify: string | null
}

export interface OutageOut {
  configured: boolean
  problems: string[]
  mode: OutageMode
  mode_actor: string | null
  mode_reason: string | null
  mode_changed_at: string | null
  mode_expires_at?: string | null
  override_max_hours?: number
  tripped: boolean
  bad_streak: number
  healthy_since: string | null
  auto_changed_at: string | null
  effective: boolean
  effective_changed_at: string | null
  lane: 'github-actions' | 'woodpecker'
  last_sample_at: string | null
  stale: boolean
  actuate: boolean
  guard_until: string | null
  signals: OutageSignal[]
  thresholds: {
    trip_samples: number
    clear_minutes: number
    missing_run_minutes: number
    stuck_queued_minutes: number
    tick_seconds: number
  }
  repos: OutageRepo[]
  slack: { mode: string; channel: string | null }
  events: OutageEvent[]
  workflows?: OutageWorkflow[]
}

/** A repo onboarded through POST /api/roadrunner/repos (primary: Roadrunner deploys every push). */
export interface RoadrunnerRepo {
  repo: string
  mode: 'primary' | 'ci'
  branch: string
  woodpecker_repo_id: number | null
  deploy_workflows: string
  created_by: string
  created_at: string
  updated_at: string
  last_check: { sha?: string; verdict?: string; detail?: string; at?: string }
  cicd_url: string | null
}

export interface OutageSample {
  at: string
  bad: boolean
  tripped: boolean
  effective: boolean
  mode: string
  states: Record<string, SignalState>
}

export interface OutageTimeline {
  since: string
  until: string
  samples: OutageSample[]
  events: OutageEvent[]
}

export interface BacktestIncident {
  id: string
  name: string
  label: 'actions_outage' | 'other_actions'
  note: string
  impact: string
  url: string
  created_at: string
  resolved_at: string | null
  component_impact: [string, string] | null
  tripped: boolean
  trip_at: string | null
  clear_at: string | null
  trip_delay_min: number | null
  clear_after_recovery_min: number | null
  on_minutes: number | null
}

export interface BacktestOut {
  window: { start: string; end: string; tick_seconds: number }
  config: {
    trip_samples: number
    clear_after_min: number
    missing_run_after_min: number
    stuck_queued_after_min: number
  }
  summary: {
    actions_outages: number
    actions_outages_tripped: number
    missed: string[]
    median_trip_delay_min: number | null
    max_trip_delay_min: number | null
    non_actions_incidents: number
    non_actions_incidents_tripped: number
    trips: number
    false_positive_trips: number
    drill_trips: number
  }
  incidents: BacktestIncident[]
  trips: {
    trip_at: string
    clear_at: string | null
    cause: string[]
    incidents: string[]
    drill: string | null
    false_positive: boolean
  }[]
  negatives: {
    id: string
    name: string
    impact: string
    components: string[]
    kind: string
    created_at: string
    resolved_at: string | null
    tripped: boolean
  }[]
}

// ---------------------------------------------------------------- webhook health

export interface WebhookReconciler {
  role: string
  host: string
  alive: boolean
  last_tick_at: string | null
  last_success_at: string | null
  github_ok: boolean
  woodpecker_ok: boolean
  standby: boolean
  repos: number
}

export interface WebhookRepoFailures {
  repo: string
  failed_24h: number
  deliveries_24h: number
}

export interface WebhookHealthOut {
  state: 'ok' | 'degraded' | 'down' | 'unknown' | 'unconfigured'
  detail: string | null
  last_delivery_at: string | null
  deliveries_24h: number
  failed_24h: number
  redelivered_24h: number
  reconciled_24h: number
  missing_now: number
  oldest_missing_s: number
  reconcilers: WebhookReconciler[]
  failing_repos: WebhookRepoFailures[]
}

/** POST /api/roadrunner/mode answer. */
export interface ModeChange {
  scope: 'repo' | 'all'
  mode: 'gha' | 'roadrunner'
  dry_run: boolean
  changed: boolean
  previous: string
  plan: { repo: string; action: string; detail: string }[]
  skipped: { repo: string; action: string; detail: string }[]
  warnings: string[]
  fleet: FleetMode
  actor: string
}
