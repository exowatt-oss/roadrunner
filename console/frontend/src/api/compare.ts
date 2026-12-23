import { keepPreviousData, useQuery } from '@tanstack/react-query'

import type { AnalyticsMeta } from './analytics'
import { fetchApi } from './client'

/** Mirrors backend/src/app/analytics/compare.py (GET /api/compare?window=7d|30d). */

export type CompareWindow = '7d' | '30d'

export interface Dist {
  n: number
  p50?: number | null
  p95?: number | null
}

export interface Verdict {
  direction: 'faster' | 'slower' | 'even' | 'unknown'
  factor?: number | null
}

export interface CompareRepo {
  repo: string
  name: string
  repo_id: number
  gha: {
    runs: number
    success_rate?: number | null
    run: Dist
    queue: Dist
    wall_p50?: number | null
    workflows: string[]
  }
  lane: {
    runs: number
    success_rate?: number | null
    cold: Dist
    warm: Dist
    cache_hits: Dist
    executed: Dist
    queue: Dist
    wall_p50?: number | null
  }
  deploy: { gha: Dist; lane: Dist }
  ratio?: number | null
  sufficient: boolean
  insufficient_reason?: string | null
  gha_runs_per_week: number
  gha_minutes_per_week: number
  weight_share?: number | null
}

export interface CompareTotals {
  repos: number
  sufficient: number
  faster: number
  slower: number
  weighted_speedup?: number | null
  weighted: Verdict
  median_ratio?: number | null
  median: Verdict
  top_repo?: string | null
  top_share?: number | null
  weighted_without_top?: number | null
  without_top: Verdict
  gha_runs_per_week: number
  wall_min_per_week_gha: number
  wall_min_per_week_lane: number
  wall_min_saved_per_week: number
  machine_min_per_week_gha: number
  machine_min_per_week_lane: number
  gha_minutes_per_week: number
  usd_avoided_per_week: number
  usd_per_min: number
  price_source: string
}

export interface CompareOut extends AnalyticsMeta {
  window: CompareWindow
  gha_synced_at?: string | null
  totals: CompareTotals
  repos: CompareRepo[]
}

export const useCompare = (window: CompareWindow) =>
  useQuery({
    queryKey: ['compare', window],
    queryFn: () => fetchApi<CompareOut>(`/compare?window=${window}`),
    // The server caches for 10 minutes; GitHub Actions syncs every 10 minutes.
    refetchInterval: 300_000,
    staleTime: 120_000,
    placeholderData: keepPreviousData,
  })
