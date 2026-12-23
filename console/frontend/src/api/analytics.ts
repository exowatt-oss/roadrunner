import { keepPreviousData, useQuery } from '@tanstack/react-query'

import { fetchApi } from './client'

/** Mirrors backend/src/app/analytics/schemas.py. */

export interface AnalyticsMeta {
  configured: boolean
  days: number
  since: string
  until: string
  collecting_since?: string | null
  problems: string[]
}

export interface Quantiles {
  n: number
  p50?: number | null
  p95?: number | null
}

export interface DayPoint {
  day: string
  runs: number
  failed: number
  ci_p50?: number | null
}

export interface FleetRepo {
  repo_id: number
  repo: string
  name: string
  woodpecker_url?: string | null
  last?: {
    number: number
    status: string
    event?: string | null
    created?: string | null
    duration_s?: number | null
    url?: string | null
  } | null
  runs: number
  finished: number
  success_rate?: number | null
  success_rate_7d?: number | null
  success_rate_30d?: number | null
  ci: Quantiles
  ci_cold: Quantiles
  ci_warm: Quantiles
  ci_cached: Quantiles
  deploy: Quantiles
  queue: Quantiles
  failsafe_deploys: number
  failsafe_deploys_30d: number
  last_failsafe_deploy?: string | null
  daily: DayPoint[]
}

export interface FleetOut extends AnalyticsMeta {
  repos: FleetRepo[]
  totals: {
    runs: number
    finished: number
    success_rate?: number | null
    ci: Quantiles
    queue: Quantiles
    failsafe_deploys: number
    cold: number
    warm: number
    cached: number
  }
}

export type CacheState = 'cold' | 'warm' | 'cached' | 'ran'

export interface RunPoint {
  at: string
  v: number
  number: number
  status: string
  state?: CacheState | null
}

export interface Distribution {
  repo_id: number
  repo: string
  name: string
  n: number
  p10?: number | null
  p25?: number | null
  p50?: number | null
  p75?: number | null
  p90?: number | null
  p95?: number | null
  max?: number | null
  points: RunPoint[]
}

export interface StepTiming {
  repo: string
  name: string
  workflow: string
  step: string
  n: number
  p50?: number | null
  p95?: number | null
  max?: number | null
}

export interface ConcurrencyPoint {
  t: string
  running_max: number
  running_avg: number
  waiting_max: number
}

export interface TimingOut extends AnalyticsMeta {
  distributions: Distribution[]
  steps: StepTiming[]
  queue: { at: string; v: number; repo: string; number: number }[]
  queue_daily: { day: string; n: number; p50?: number | null; p95?: number | null }[]
  concurrency: {
    cap: number
    bucket_s: number
    peak: number
    peak_at?: string | null
    at_cap_share?: number | null
    busy_share?: number | null
    waiting_peak: number
    series: ConcurrencyPoint[]
  }
  cache: {
    ratio?: number | null
    ops: number
    cached: number
    traces: number
    repos: { repo: string; name: string; traces: number; pipelines: number; ops: number; cached: number; ratio?: number | null }[]
    points: { at: string; repo: string; number: number; ratio: number; ops: number }[]
  }
}

export interface LaneStats {
  n: number
  finished: number
  success_rate?: number | null
  p50?: number | null
  p95?: number | null
  queue_p50?: number | null
  workflows: string[]
}

export interface LaneRepo {
  repo: string
  name: string
  gha_ci: LaneStats
  wp_ci: LaneStats
  wp_ci_ran: LaneStats
  wp_ci_cached: number
  gha_deploy: LaneStats
  wp_deploy: LaneStats
}

export interface LanesOut extends AnalyticsMeta {
  gha_connected: boolean
  gha_synced_at?: string | null
  repos: LaneRepo[]
}

export interface EngineOut {
  configured: boolean
  hours: number
  since: string
  until: string
  collecting_since?: string | null
  source?: string | null
  problems: string[]
  latest: {
    at?: string | null
    cpu_pct?: number | null
    iowait_pct?: number | null
    mem_used?: number | null
    mem_total?: number | null
    disk_used?: number | null
    disk_total?: number | null
    load1?: number | null
    ncpu?: number | null
    engine_active?: boolean | null
    agents_active?: number | null
    mirror_age_s?: number | null
    cache_bytes?: number | null
    uptime_s?: number | null
    wp_running?: number | null
    wp_pending?: number | null
    workers?: number | null
  }
  series: {
    t: string
    cpu_pct?: number | null
    mem_pct?: number | null
    disk_used?: number | null
    load1?: number | null
    wp_running?: number | null
    wp_pending?: number | null
  }[]
  bucket_s: number
  workers?: number | null
  peaks: Record<string, number | null>
}

// History changes once a minute (the collector's cadence); poll calmly and keep
// the previous frame while a new range loads.
const REFRESH_MS = 60_000

function useAnalytics<T>(key: string, path: string) {
  return useQuery({
    queryKey: ['analytics', key, path],
    queryFn: () => fetchApi<T>(path),
    refetchInterval: REFRESH_MS,
    staleTime: 15_000,
    placeholderData: keepPreviousData,
  })
}

export const useFleet = (days: number) => useAnalytics<FleetOut>('fleet', `/analytics/fleet?days=${days}`)
export const useTiming = (days: number, repoId?: number | null) =>
  useAnalytics<TimingOut>('timing', `/analytics/timing?days=${days}${repoId ? `&repo_id=${repoId}` : ''}`)
export const useLanes = (days: number) => useAnalytics<LanesOut>('lanes', `/analytics/lanes?days=${days}`)
export const useEngine = (hours: number) => useAnalytics<EngineOut>('engine', `/analytics/engine?hours=${hours}`)
