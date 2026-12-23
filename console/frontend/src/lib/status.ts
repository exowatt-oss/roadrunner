import {
  Circle,
  CircleCheck,
  CircleMinus,
  CircleX,
  Clock,
  LoaderCircle,
  TriangleAlert,
  Unplug,
  type LucideIcon,
} from 'lucide-react'

export type Tone = 'ok' | 'fail' | 'run' | 'wait' | 'skip' | 'warn' | 'idle' | 'off'

interface ToneSpec {
  icon: LucideIcon
  mark: string // icon color
  ink: string // text color
  chip: string // subtle background
  dot: string // solid fill (dots, bars)
  spin?: boolean
}

export const TONES: Record<Tone, ToneSpec> = {
  ok: { icon: CircleCheck, mark: 'text-ok', ink: 'text-ok-ink', chip: 'bg-ok-soft', dot: 'bg-ok' },
  fail: { icon: CircleX, mark: 'text-fail', ink: 'text-fail-ink', chip: 'bg-fail-soft', dot: 'bg-fail' },
  run: { icon: LoaderCircle, mark: 'text-run', ink: 'text-run-ink', chip: 'bg-run-soft', dot: 'bg-run', spin: true },
  wait: { icon: Clock, mark: 'text-idle', ink: 'text-muted', chip: 'bg-selected', dot: 'bg-idle' },
  skip: { icon: CircleMinus, mark: 'text-idle', ink: 'text-muted', chip: 'bg-selected', dot: 'bg-idle' },
  warn: { icon: TriangleAlert, mark: 'text-warn', ink: 'text-warn-ink', chip: 'bg-warn-soft', dot: 'bg-warn' },
  idle: { icon: Circle, mark: 'text-idle', ink: 'text-muted', chip: 'bg-selected', dot: 'bg-idle' },
  off: { icon: Unplug, mark: 'text-idle', ink: 'text-muted', chip: 'bg-selected', dot: 'bg-idle' },
}

const MAP: Record<string, [Tone, string]> = {
  // Woodpecker / GitHub results
  success: [ 'ok', 'Success' ],
  succeeded: [ 'ok', 'Success' ],
  failure: [ 'fail', 'Failed' ],
  failed: [ 'fail', 'Failed' ],
  error: [ 'fail', 'Error' ],
  killed: [ 'skip', 'Killed' ],
  canceled: [ 'skip', 'Canceled' ],
  cancelled: [ 'skip', 'Canceled' ],
  declined: [ 'skip', 'Declined' ],
  skipped: [ 'skip', 'Skipped' ],
  running: [ 'run', 'Running' ],
  pending: [ 'wait', 'Pending' ],
  created: [ 'wait', 'Created' ],
  blocked: [ 'warn', 'Needs approval' ],
  // Worker states
  busy: [ 'run', 'Busy' ],
  idle: [ 'ok', 'Idle' ],
  provisioning: [ 'wait', 'Provisioning' ],
  deleting: [ 'skip', 'Deleting' ],
  unused: [ 'skip', 'No job' ],
  // Lane health
  healthy: [ 'ok', 'Healthy' ],
  degraded: [ 'warn', 'Degraded' ],
  down: [ 'fail', 'Down' ],
  unconfigured: [ 'off', 'Not connected' ],
  // Upstream connection
  connected: [ 'ok', 'Connected' ],
  demo: [ 'warn', 'Sample data' ],
}

export function describeStatus(status: string | null | undefined): { tone: Tone; label: string } {
  const key = (status ?? '').toLowerCase()
  const hit = MAP[key]
  if (hit) return { tone: hit[0], label: hit[1] }
  return { tone: 'idle', label: key ? key[0].toUpperCase() + key.slice(1) : 'Unknown' }
}
