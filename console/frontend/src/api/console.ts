// Console contract, mirrors backend/src/app/analytics/console_schemas.py.
import { keepPreviousData, useQuery } from '@tanstack/react-query'

import { fetchApi } from './client'
import type { DayPoint, LaneRepo, Quantiles, StepTiming } from './analytics'
import type { PipelineSummary, QueueOut, RepoSummary, RunKind } from './types'

export interface Typical {
  cls: string
  n: number
  p50?: number | null
  p95?: number | null
}

export interface RepoHealth {
  state: 'healthy' | 'flaky' | 'failing' | 'idle'
  success_rate_7d?: number | null
  success_rate_30d?: number | null
  failing_streak: number
  last_main_number?: number | null
  last_main_status?: string | null
  last_main_at?: string | null
  runs_7d: number
}

export interface RunPoint {
  number: number
  at: string
  duration_s: number
  ci_s?: number | null
  deploy_s?: number | null
  status: string
  kind: RunKind
  cls: 'pr' | 'main' | 'deploy'
  ci_state?: string | null
}

export interface DeployEvent {
  lane: 'woodpecker' | 'github-actions'
  at: string
  sha?: string | null
  outcome: 'deployed' | 'failed' | 'canceled' | 'running'
  duration_s?: number | null
  number?: number | null
  run_id?: number | null
  workflow?: string | null
  trigger?: string | null
  url?: string | null
}

export interface FailsafeReadiness {
  ready: boolean
  watched: boolean
  deploy_workflows: string[]
  target?: string | null
  switch?: 'on' | 'off' | string | null
  switch_at?: string | null
  lane?: 'github-actions' | 'woodpecker' | null
  mode?: string | null
  interlock: 'armed' | 'unarmed'
  last_deploy_number?: number | null
  last_deploy_at?: string | null
  last_deploy_trigger?: string | null
  deploys: number
  gaps: string[]
}

export interface Attention {
  severity: 'critical' | 'warning' | 'info'
  key: string
  title: string
  detail?: string | null
  route?: string | null
  at?: string | null
  repo_id?: number | null
  /** Full name, when the item is about one repo. */
  repo?: string | null
  /** The run, when the item is about one run. */
  number?: number | null
}

export interface LiveRun {
  run: PipelineSummary
  elapsed_s?: number | null
  typical_s?: number | null
  typical_cls?: string | null
  steps_total: number
  steps_done: number
  current_step?: string | null
  current_workflow?: string | null
}

export interface StripRun {
  number: number
  status: string
  duration_s?: number | null
  kind?: RunKind | null
  at?: string | null
}

export interface RepoTile {
  repo: RepoSummary
  health: RepoHealth
  ci_p50?: number | null
  deploy_p50?: number | null
  failsafe_deploys_30d: number
  last_failsafe_deploy?: string | null
  switch?: string | null
  strip: StripRun[]
}

export interface Slots {
  cap: number
  running: number
  pending: number
  waiting_on_deps: number
  agents_online?: number | null
  agents_total?: number | null
  paused: boolean
}

export interface EngineGlance {
  at?: string | null
  cpu_pct?: number | null
  mem_pct?: number | null
  disk_pct?: number | null
  cache_bytes?: number | null
  engine_active?: boolean | null
}

export interface PulsePoint {
  t: string
  runs: number
  failed: number
  deployed: number
}

export interface NowOut {
  generated_at: string
  configured: boolean
  slots: Slots
  queue?: QueueOut | null
  live: LiveRun[]
  /** Trouble with the CI system itself, right now. */
  attention: Attention[]
  /** Red main lines and pipelines awaiting approval, newest first (marked read per browser). */
  failing: Attention[]
  repos: RepoTile[]
  activity: PipelineSummary[]
  engine?: EngineGlance | null
  today: Record<string, number>
  pulse: PulsePoint[]
  problems: string[]
}

export interface RunsOut {
  configured: boolean
  runs: PipelineSummary[]
  counts: Record<string, number>
  next_offset?: number | null
  problems: string[]
}

export interface RepoInsightsOut {
  configured: boolean
  days: number
  since: string
  until: string
  repo: RepoSummary
  health: RepoHealth
  ci_pr: Quantiles
  ci_main: Quantiles
  ci_cold: Quantiles
  ci_warm: Quantiles
  ci_cached: Quantiles
  deploy: Quantiles
  queue: Quantiles
  runs: number
  points: RunPoint[]
  daily: DayPoint[]
  deploys: DeployEvent[]
  failsafe: FailsafeReadiness
  compare?: LaneRepo | null
  steps: StepTiming[]
  problems: string[]
}

export interface GhaRun {
  run_id: number
  workflow: string
  kind: string
  event?: string | null
  status?: string | null
  conclusion?: string | null
  duration_s?: number | null
  url: string
}

export interface RunContextOut {
  configured: boolean
  cls: string
  typical: Typical
  ci_typical: Typical
  deploy_typical: Typical
  steps: Record<string, Typical>
  previous?: PipelineSummary | null
  gha: GhaRun[]
  readiness?: FailsafeReadiness | null
  problems: string[]
}

const LIVE_MS = 3_000
const CALM_MS = 10_000

export function useFleetNow() {
  return useQuery({
    queryKey: ['now'],
    queryFn: () => fetchApi<NowOut>('/now'),
    refetchInterval: (q) => {
      const d = q.state.data
      return d && (d.live.length || d.slots.running || d.slots.pending) ? LIVE_MS : CALM_MS
    },
    staleTime: 1_000,
  })
}

export function useRuns(args: { repoId?: number | null; kind?: string | null; status?: string | null; days?: number; limit: number }) {
  const qs = new URLSearchParams()
  if (args.repoId) qs.set('repo_id', String(args.repoId))
  if (args.kind) qs.set('kind', args.kind)
  if (args.status) qs.set('status', args.status)
  qs.set('days', String(args.days ?? 14))
  qs.set('limit', String(args.limit))
  return useQuery({
    queryKey: ['runs', args.repoId ?? null, args.kind ?? null, args.status ?? null, args.days ?? 14, args.limit],
    queryFn: () => fetchApi<RunsOut>(`/runs?${qs.toString()}`),
    placeholderData: keepPreviousData,
    refetchInterval: (q) =>
      q.state.data?.runs.some((r) => ['running', 'pending', 'blocked'].includes(r.status)) ? LIVE_MS : CALM_MS * 2,
    staleTime: 2_000,
  })
}

export function useRepoInsights(repoId: number, days: number) {
  return useQuery({
    queryKey: ['repo-insights', repoId, days],
    queryFn: () => fetchApi<RepoInsightsOut>(`/repos/${repoId}/insights?days=${days}`),
    placeholderData: keepPreviousData,
    refetchInterval: 30_000,
    staleTime: 10_000,
  })
}

export function useRunContext(repoId: number, number: number, live: boolean) {
  return useQuery({
    queryKey: ['run-context', repoId, number, live],
    queryFn: () => fetchApi<RunContextOut>(`/pipelines/${repoId}/${number}/context`),
    refetchInterval: live ? 15_000 : false,
    staleTime: live ? 5_000 : 60_000,
  })
}
