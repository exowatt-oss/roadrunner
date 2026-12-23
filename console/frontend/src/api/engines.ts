// Engines contract, mirrors EnginesOut in backend/src/app/schemas.py (GET /api/engines).
import { keepPreviousData, useQuery } from '@tanstack/react-query'

import { fetchApi } from './client'

export interface EngineAgent {
  id: number
  name: string
  capacity: number
  running: number
  online: boolean
  paused: boolean
  last_contact?: string | null
}

export interface EngineToday {
  pipelines: number
  failed: number
  /** Busy slot minutes: every workflow's run time summed (parallel workflows each count). */
  minutes: number
  /** Pipeline wall minutes: first workflow start to last workflow end, per pipeline. */
  wall_minutes?: number
  /** Workflows marked running past the cap (counted at the cap). */
  hung?: number
}

export interface EngineHost {
  key: string
  label: string
  host: string
  nodename?: string | null
  /** False: known only from its Woodpecker agents (no node_exporter address yet). */
  metrics: boolean
  reachable: boolean
  problem?: string | null
  engine_active?: boolean | null
  engine_uptime_s?: number | null
  sessions?: number | null
  execs?: number | null
  engine_mem?: number | null
  engine_mem_max?: number | null
  oom_kills?: number | null
  /** Kernel OOM kills on the VM (any process) in the last 24 h / 7 d; last one (unix s). */
  vm_oom_kills_24h?: number | null
  vm_oom_kills_7d?: number | null
  last_oom_kill?: number | null
  cache_entries?: number | null
  agent_units?: number | null
  cpu_pct?: number | null
  iowait_pct?: number | null
  ncpu?: number | null
  load1?: number | null
  mem_used?: number | null
  mem_total?: number | null
  disk_used?: number | null
  disk_total?: number | null
  cache_bytes?: number | null
  cache_total?: number | null
  uptime_s?: number | null
  agents: EngineAgent[]
  slots: number
  running: number
  today: EngineToday
}

export interface EngineQueue {
  available: boolean
  pending: number
  waiting_on_deps: number
  running: number
  idle_workers: number
  capacity: number
  paused: boolean
}

export interface EnginesOut {
  generated_at: string
  since: string
  source: 'ENGINE_HOSTS' | 'ENGINE_NODE_EXPORTER_URL' | 'unconfigured' | 'demo' | string
  engines: EngineHost[]
  unassigned_agents: EngineAgent[]
  queue: EngineQueue
  today: EngineToday
  problems: string[]
}

/** The browser's local midnight, so "today" means the viewer's day. */
function localMidnight(): string {
  const d = new Date()
  d.setHours(0, 0, 0, 0)
  return d.toISOString()
}

export function useEngines() {
  const since = localMidnight()
  return useQuery({
    queryKey: ['engines', since],
    queryFn: () => fetchApi<EnginesOut>(`/engines?since=${encodeURIComponent(since)}`),
    refetchInterval: 10_000,
    staleTime: 5_000,
    placeholderData: keepPreviousData,
  })
}
