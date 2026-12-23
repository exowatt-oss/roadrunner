import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { ApiError, fetchApi } from './client'
import type {
  BacktestOut,
  OutageMode,
  OutageOut,
  OutageTimeline,
  PipelineOut,
  ReposOut,
  RoadrunnerRepo,
  LaneMode,
  LanesOut,
  ModeChange,
  RepoLane,
  StepLogsOut,
  TraceLogsOut,
  TraceOut,
  TraceSearchOut,
  User,
  WebhookHealthOut,
} from './types'

// Poll cadence. The backend caches upstream reads for ~2.5 s, so many open
// tabs cost the CI systems one request per window.
const LIVE_MS = 3_000
const CALM_MS = 10_000

const ACTIVE = new Set(['running', 'pending', 'blocked'])
export const isActive = (status?: string | null) => !!status && ACTIVE.has(status)

export interface MeResult {
  user: User | null
  /** From the 401 body when the operator set ROADRUNNER_SIGN_IN_URL (forwarded auth mode). */
  signInUrl: string | null
}

function signInUrlFrom(body: unknown): string | null {
  if (!body || typeof body !== 'object' || !('detail' in body)) return null
  const detail = (body as { detail?: unknown }).detail
  if (detail && typeof detail === 'object' && 'sign_in_url' in detail) {
    const url = (detail as { sign_in_url?: unknown }).sign_in_url
    return typeof url === 'string' && url ? url : null
  }
  return null
}

export function useMe() {
  return useQuery({
    queryKey: ['me'],
    queryFn: async (): Promise<MeResult> => {
      try {
        return { user: await fetchApi<User>('/auth/me'), signInUrl: null }
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) return { user: null, signInUrl: signInUrlFrom(err.body) }
        throw err
      }
    },
    retry: false,
    staleTime: 60_000,
  })
}

/** Sign out through ROADRUNNER_SIGN_OUT_URL; returns false when the console has none. */
export async function logout(): Promise<boolean> {
  const data = await fetchApi<{ logout_url: string | null }>('/auth/logout')
  if (!data.logout_url) return false
  window.location.href = data.logout_url
  return true
}

export function useRepos() {
  return useQuery({
    queryKey: ['repos'],
    queryFn: () => fetchApi<ReposOut>('/pipelines/repos'),
    refetchInterval: (q) =>
      q.state.data?.repos.some((r) => isActive(r.last_pipeline?.status)) ? LIVE_MS : CALM_MS,
    staleTime: 1_000,
  })
}

export function usePipeline(repoId: number, number: number) {
  return useQuery({
    queryKey: ['pipeline', repoId, number],
    queryFn: () => fetchApi<PipelineOut>(`/pipelines/${repoId}/${number}`),
    refetchInterval: (q) => {
      const p = q.state.data?.pipeline
      if (q.state.data?.problem) return CALM_MS
      return p && !isActive(p.status) ? false : LIVE_MS
    },
    staleTime: 1_000,
  })
}

export function useStepLogs(
  repoId: number,
  number: number,
  stepId: number | null,
  live: boolean,
) {
  return useQuery({
    // `live` in the key: once the step ends, fetch the complete log once more
    // instead of keeping the last live poll for five minutes.
    queryKey: ['steplogs', repoId, number, stepId, live],
    queryFn: () =>
      fetchApi<StepLogsOut>(
        `/pipelines/${repoId}/${number}/logs/${stepId}?finished=${live ? 'false' : 'true'}`,
      ),
    enabled: stepId != null,
    // Bridge the live → finished key change for the same step only.
    placeholderData: (prev, prevQuery) => (prevQuery?.queryKey[3] === stepId ? prev : undefined),
    refetchInterval: live ? 2_000 : false,
    staleTime: live ? 1_000 : 5 * 60_000,
  })
}

export interface TraceSearchArgs {
  sha?: string | null
  repo?: string | null
  /** Woodpecker pipeline number: several pipelines often build one commit. */
  pipeline?: number | null
  since?: string | null
  until?: string | null
  live: boolean
}

export function useTraceSearch(args: TraceSearchArgs, enabled: boolean) {
  const qs = new URLSearchParams()
  if (args.sha) qs.set('sha', args.sha)
  if (args.repo) qs.set('repo', args.repo)
  if (args.pipeline) qs.set('pipeline', String(args.pipeline))
  if (args.since) qs.set('since', args.since)
  if (args.until) qs.set('until', args.until)
  return useQuery({
    queryKey: ['traces', args.sha, args.repo, args.pipeline, args.since, args.until, args.live],
    queryFn: () => fetchApi<TraceSearchOut>(`/traces?${qs.toString()}`),
    enabled,
    refetchInterval: args.live ? 5_000 : false,
    staleTime: args.live ? 2_000 : 60_000,
  })
}

export function useTrace(traceId: string | null, live: boolean) {
  return useQuery({
    // `live` is part of the key so the first settled fetch after a run ends
    // isn't served from the last live poll (the root span lands last).
    queryKey: ['trace', traceId, live],
    queryFn: () => fetchApi<TraceOut>(`/traces/${traceId}?live=${live}`),
    enabled: !!traceId,
    placeholderData: keepPreviousData,
    refetchInterval: live ? 5_000 : false,
    staleTime: live ? 2_000 : 5 * 60_000,
  })
}

export function useTraceLogs(
  traceId: string | null,
  start: string | null,
  durationMs: number,
  live: boolean,
) {
  return useQuery({
    queryKey: ['tracelogs', traceId, live ? 'live' : Math.round(durationMs)],
    queryFn: () =>
      fetchApi<TraceLogsOut>(
        `/traces/${traceId}/logs?start=${encodeURIComponent(start ?? '')}&duration_ms=${Math.round(durationMs)}`,
      ),
    enabled: !!traceId && !!start,
    refetchInterval: live ? 5_000 : false,
    staleTime: live ? 2_000 : 5 * 60_000,
  })
}

export type { User }

// ---------------------------------------------------------------- Outage Monitor

export function useOutage() {
  return useQuery({
    queryKey: ['outage'],
    queryFn: () => fetchApi<OutageOut>('/outage'),
    refetchInterval: (q) => (q.state.data?.effective || q.state.data?.tripped ? LIVE_MS * 3 : CALM_MS * 2),
    staleTime: 1_000,
  })
}

export function useRoadrunnerRepos() {
  return useQuery({
    queryKey: ['roadrunner-repos'],
    queryFn: () => fetchApi<RoadrunnerRepo[]>('/roadrunner/repos'),
    refetchInterval: 60_000,
    staleTime: 10_000,
  })
}

export function useLanes() {
  return useQuery({
    queryKey: ['roadrunner-lanes'],
    queryFn: () => fetchApi<LanesOut>('/roadrunner/lanes'),
    refetchInterval: 30_000,
    staleTime: 5_000,
  })
}

export function useSetLane() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ repo, ...body }: { repo: string; mode: LaneMode; reason: string }) =>
      fetchApi<RepoLane>(`/roadrunner/lanes/${repo}`, { method: 'PUT', body: { ...body, confirm: true } }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['roadrunner-lanes'] })
      void qc.invalidateQueries({ queryKey: ['outage'] })
    },
  })
}

export function useSetMode() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (body: {
      scope: 'repo' | 'all'
      repo?: string
      mode: 'gha' | 'roadrunner'
      reason: string
      dry_run?: boolean
      confirm?: boolean
    }) => fetchApi<ModeChange>('/roadrunner/mode', { method: 'POST', body }),
    onSuccess: (out) => {
      if (out.dry_run) return
      void qc.invalidateQueries({ queryKey: ['roadrunner-lanes'] })
      void qc.invalidateQueries({ queryKey: ['outage'] })
    },
  })
}

export function useOutageTimeline(hours: number) {
  return useQuery({
    queryKey: ['outage-timeline', hours],
    queryFn: () => fetchApi<OutageTimeline>(`/outage/timeline?hours=${hours}`),
    placeholderData: keepPreviousData,
    refetchInterval: 60_000,
    staleTime: 10_000,
  })
}

export function useBacktest() {
  return useQuery({
    queryKey: ['outage-backtest'],
    queryFn: () => fetchApi<BacktestOut>('/outage/backtest'),
    staleTime: Infinity,
  })
}

export function useSetOverride() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (body: { mode: OutageMode; reason: string }) =>
      fetchApi<OutageOut>('/outage/override', { method: 'POST', body: { ...body, confirm: true } }),
    onSuccess: (data) => {
      qc.setQueryData(['outage'], data)
      void qc.invalidateQueries({ queryKey: ['outage-timeline'] })
    },
  })
}

export function useWebhookHealth() {
  return useQuery({
    queryKey: ['webhook-health'],
    queryFn: () => fetchApi<WebhookHealthOut>('/webhooks/health'),
    refetchInterval: 30_000,
    staleTime: 10_000,
  })
}
