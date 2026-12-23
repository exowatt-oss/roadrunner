/** What a run is, in words and marks. Pure; unit-tested. */
import {
  Clock,
  CloudUpload,
  GitCommitHorizontal,
  GitPullRequest,
  Hand,
  Rocket,
  RotateCcw,
  ShieldAlert,
  Tag,
  type LucideIcon,
} from 'lucide-react'

import type { DeployOutcome, DeployTarget, PipelineSummary, RunKind, Trigger } from '@/api/types'

export interface KindSpec {
  label: string
  long: string
  icon: LucideIcon
  /** shipped = brand orange (something reached production); alert = amber; plain = neutral. */
  tone: 'shipped' | 'alert' | 'plain'
}

export const KIND: Record<RunKind, KindSpec> = {
  first_deploy: { label: 'First deploy', long: 'First Roadrunner deploy', icon: Rocket, tone: 'shipped' },
  deploy: { label: 'Deploy', long: 'Roadrunner deploy', icon: CloudUpload, tone: 'shipped' },
  watcher: { label: 'Watcher trip', long: 'Started by the outage watcher', icon: ShieldAlert, tone: 'alert' },
  reconcile: { label: 'Sweeper', long: 'Started by the webhook sweeper', icon: RotateCcw, tone: 'plain' },
  manual: { label: 'Manual', long: 'Started by hand', icon: Hand, tone: 'plain' },
  cron: { label: 'Scheduled', long: 'Scheduled run', icon: Clock, tone: 'plain' },
  pr: { label: 'PR checks', long: 'Pull-request checks', icon: GitPullRequest, tone: 'plain' },
  push: { label: 'Push CI', long: 'CI on push', icon: GitCommitHorizontal, tone: 'plain' },
  tag: { label: 'Tag', long: 'Tag build', icon: Tag, tone: 'plain' },
}

export function kindOf(run: Pick<PipelineSummary, 'kind' | 'event'>): RunKind {
  if (run.kind && run.kind in KIND) return run.kind
  const ev = (run.event ?? '').toLowerCase()
  if (ev.startsWith('pull_request')) return 'pr'
  if (ev === 'manual') return 'manual'
  if (ev === 'cron') return 'cron'
  if (ev === 'tag') return 'tag'
  return 'push'
}

export const TRIGGER_LABEL: Record<Trigger, string> = {
  webhook: 'Webhook',
  watcher: 'Outage watcher',
  reconcile: 'Sweeper reconcile',
  manual: 'Manual',
  cron: 'Schedule',
  deployment: 'Deployment',
}

/** "Webhook · push by Reneginf", "Outage watcher trip", "Manual · alice-gh". */
export function triggerText(run: Pick<PipelineSummary, 'trigger' | 'event' | 'author'>): string {
  const t = run.trigger ?? 'webhook'
  const ev = (run.event ?? '').replace('pull_request', 'pull request').replace('_', ' ')
  switch (t) {
    case 'watcher':
      return 'Outage watcher handed this commit to Roadrunner'
    case 'reconcile':
      return 'Webhook sweeper re-created a missed pipeline'
    case 'manual':
      return run.author ? `Started by hand · ${run.author}` : 'Started by hand'
    case 'cron':
      return 'Scheduled run'
    case 'deployment':
      return 'Deployment event'
    default:
      return run.author ? `Webhook · ${ev || 'push'} by ${run.author}` : `Webhook · ${ev || 'push'}`
  }
}

export const TARGET_LABEL: Record<DeployTarget, string> = {
  provisioning: 'apps platform',
  'ecr-ssm': 'ECR + SSM',
  'ecr-ecs': 'ECR + ECS',
  cdk: 'AWS CDK',
  compose: 'Compose · SSH',
}

export function targetLabel(t?: string | null): string | null {
  return t && t in TARGET_LABEL ? TARGET_LABEL[t as DeployTarget] : null
}

/** One sentence for the deploy step's verdict. */
export function deployVerdict(
  outcome: DeployOutcome | null | undefined,
  run: Pick<PipelineSummary, 'event' | 'status'>,
  target?: string | null,
): { text: string; tone: 'shipped' | 'fail' | 'plain' } | null {
  const where = targetLabel(target)
  switch (outcome) {
    case 'deployed':
      return { text: where ? `Deployed via ${where}` : 'Deployed by Roadrunner', tone: 'shipped' }
    case 'failed':
      return { text: 'The Roadrunner deploy failed', tone: 'fail' }
    case 'skipped':
      return { text: 'Interlock skipped: already deployed (GitHub Actions or an earlier run)', tone: 'plain' }
    case 'off':
      return { text: 'Deploy switch off: GitHub Actions owns deploys', tone: 'plain' }
    case 'unknown':
      return { text: 'Deploy step ran; no interlock verdict in its log', tone: 'plain' }
    default:
      if ((run.event ?? '').startsWith('pull_request')) return { text: 'PR checks never deploy', tone: 'plain' }
      return null
  }
}

// ----------------------------------------------------------------- repo identity

/** Hand-placed hues so the demo repos never share a tint. Others hash into the ring. */
const HUES: Record<string, number> = {
  'web-app': 235,
  'agent-core': 290,
  'inventory-sync': 60,
  'api-service': 170,
  'demo-repo': 200,
  reports: 320,
  'inventory-management': 130,
  'compliance-app': 260,
  qa: 95,
  'legal-tracker': 345,
  'docs-site': 215,
}
const RING = [235, 290, 60, 170, 200, 320, 130, 260, 95, 345, 215]

export function repoShort(full: string | null | undefined): string {
  return (full ?? '').split('/').pop() || '?'
}

export function repoHue(full: string | null | undefined): number {
  const n = repoShort(full).toLowerCase()
  if (n in HUES) return HUES[n]
  let h = 0
  for (const c of n) h = (h * 31 + c.charCodeAt(0)) >>> 0
  return RING[h % RING.length]
}

/** "web-app" → "WA", "agent-core" → "AC", "reports" → "Re", "compliance-app" → "CA", "p3x" → "P3". */
export function monogram(full: string | null | undefined): string {
  const name = repoShort(full)
  const parts = name.split(/[-_.\s]+/).filter(Boolean)
  if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase()
  const w = parts[0] ?? name
  if (w.length < 2) return w.toUpperCase()
  if (/\d/.test(w[1]) || w === w.toUpperCase()) return w.slice(0, 2).toUpperCase()
  return w[0].toUpperCase() + w[1].toLowerCase()
}

// ----------------------------------------------------------------- run ribbon

export interface RibbonPart {
  key: 'queue' | 'ci' | 'deploy'
  seconds: number
}

/** Queue → CI → deploy, the parts of a run's wall clock we can attribute. */
export function ribbonParts(run: Pick<PipelineSummary, 'queue_s' | 'ci_s' | 'deploy_s' | 'duration_s'>): RibbonPart[] {
  const parts: RibbonPart[] = []
  const q = run.queue_s ?? 0
  const ci = run.ci_s ?? (run.deploy_s == null ? run.duration_s ?? 0 : Math.max(0, (run.duration_s ?? 0) - run.deploy_s))
  const dep = run.deploy_s ?? 0
  if (q > 0) parts.push({ key: 'queue', seconds: q })
  if (ci > 0) parts.push({ key: 'ci', seconds: ci })
  if (dep > 0) parts.push({ key: 'deploy', seconds: dep })
  return parts
}

/** "+41s vs p50" / "12s faster than p50" / "about typical". */
export function vsTypical(seconds: number | null | undefined, p50: number | null | undefined): string | null {
  if (seconds == null || p50 == null || p50 <= 0) return null
  const d = seconds - p50
  if (Math.abs(d) < Math.max(3, p50 * 0.08)) return 'about typical'
  const abs = Math.abs(d)
  const txt = abs < 60 ? `${Math.round(abs)}s` : `${Math.floor(abs / 60)}m ${Math.round(abs % 60)}s`
  return d > 0 ? `${txt} slower than p50` : `${txt} faster than p50`
}

/** Elapsed vs typical → progress 0..0.97 while running (never claims done before it is). */
export function liveProgress(elapsed: number | null | undefined, typical: number | null | undefined): number | null {
  if (elapsed == null || typical == null || typical <= 0) return null
  return Math.min(0.97, elapsed / typical)
}

/** Spans keep arriving for a little while after a run ends (the exporter batches,
 * and the root span is sent last), so keep polling briefly. */
export const SETTLE_MS = 90_000
