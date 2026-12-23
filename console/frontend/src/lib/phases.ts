/**
 * Turn Dagger traces into a story: which phase each operation belongs to
 * (setup / install / test / build / publish / deploy), when each phase ran,
 * how much was cached, and the critical path (the chain of spans that decided
 * when the run ended). Pure; unit-tested.
 */
import type { Span, Step, Trace } from '@/api/types'

import type { TraceNode } from './trace'

export type Phase = 'setup' | 'install' | 'test' | 'build' | 'publish' | 'deploy'
type Klass = Phase | 'service'

export const PHASES: Phase[] = ['setup', 'install', 'test', 'build', 'publish', 'deploy']

export const PHASE_LABEL: Record<Phase, string> = {
  setup: 'Setup & images',
  install: 'Install',
  test: 'Test & lint',
  build: 'Build',
  publish: 'Publish',
  deploy: 'Deploy',
}

export const PHASE_VAR: Record<Phase, string> = {
  setup: 'var(--ph-setup)',
  install: 'var(--ph-install)',
  test: 'var(--ph-test)',
  build: 'var(--ph-build)',
  publish: 'var(--ph-publish)',
  deploy: 'var(--ph-deploy)',
}

// Display priority when phases overlap in time (higher wins).
const PRIORITY: Record<Phase, number> = { setup: 0, install: 1, build: 2, test: 3, publish: 4, deploy: 5 }

// Shell commands, in decision order: an exec that syncs deps *and* runs pytest is a test.
const EXEC_RULES: [Phase, RegExp][] = [
  ['deploy', /\b(cdk\s+deploy|aws\s+ssm|send-command|update-service|compose\s+up|docker\s+compose|deploy|failsafe|interlock|provisioning)\b/i],
  ['publish', /\b(docker\s+push|crane\s+(push|copy)|npm\s+publish|twine\s+upload|publish)\b/i],
  ['test', /\b(pytest|vitest|jest|playwright|go\s+test|cargo\s+test|test|tests|ruff|eslint|lint|mypy|pyright|typecheck|alembic|check)\b/i],
  ['build', /\b(build|vite|webpack|esbuild|rollup|tsc|cdk\s+synth|synth|compile|bundle|next\s+build)\b/i],
  ['install', /\b(npm\s+(ci|install|i)|pnpm|yarn|bun\s+install|uv\s+(sync|pip)|pip3?\s+install|poetry\s+install|apt-get|apt\s+install|apk\s+add|go\s+mod)\b/i],
  ['setup', /\b(psql|createdb|pg_isready|mkdir|chmod|git\s+config)\b/i],
]

// Module functions (ci-dagger and repo modules), by function name only.
const FN_RULES: [Phase, RegExp][] = [
  ['deploy', /deploy|redeploy|roll|interlock|failsafe|provisioning|ssm|ecs|compose|cdk(?!synth)/i],
  ['publish', /publish|push|ecr(?!.*deploy)/i],
  ['test', /test|lint|check|vet/i],
  ['build', /build|synth|compile|bundle/i],
  ['install', /install|deps|sync/i],
]

const CORE_TYPES = /^(Query|Container|Directory|File|Host|Module|ModuleSource|Address|CacheVolume|Secret|Service|GitRepository|GitRef|Function|Env|LLM|Engine|Client|CurrentModule|TypeDef)\./
const MODULE_FN = /^([A-Z][A-Za-z0-9_]*)\.([a-z_][A-Za-z0-9_]*)$/
const SETUP_NAMES = /^(connect|starting engine|starting session|connecting to engine|creating client|subscribing to telemetry|load workspace|loading type definitions|parsing command line arguments|load (extra )?module|load SDK|loading user defaults|filesync|resolving |remotes\.docker|HTTP (HEAD|GET)|pull |pulling |Query\.(container|host|address|moduleSource))/i

const INSTALL = EXEC_RULES.find(([p]) => p === 'install')![1]

/** The command an exec ran: the `sh -c` script, or the argv joined. Unescapes JSON. */
export function execText(call: string): string {
  const args = [...call.matchAll(/"((?:[^"\\]|\\.)*)"/g)].map((m) => m[1].replace(/\\n/g, '\n').replace(/\\"/g, '"'))
  if (!args.length) return call
  if (/^(ba|z)?sh$/.test(args[0]) && args[1] === '-c') return args.slice(2).join(' ')
  return args.join(' ')
}

/** A shell command's phase. Package-manager-only commands are installs even if a package is named "build-essential". */
export function execPhase(call: string): Phase | null {
  const text = execText(call)
  const cmds = text
    .split(/&&|\n|;|\|\|/)
    .map((c) => c.replace(/[\s…]+$/g, '').trim())
    .filter((c) => c && !/^(set\s+-|cd\s|export\s)/.test(c))
  if (cmds.length && cmds.every((c) => /^(DEBIAN_FRONTEND=\S+\s+)?(apt-get|apt|apk|yum|dnf)\b/.test(c))) return 'install'
  for (const [phase, re] of EXEC_RULES) {
    if (!re.test(text)) continue
    // "uv sync && <something else>": the something else is the real work (checks / tests).
    if (phase === 'install' && cmds.length > 1 && cmds.some((c) => !INSTALL.test(c))) return 'test'
    return phase
  }
  return null
}

export function classify(s: Span): Klass | null {
  const name = s.name
  const call = s.call ?? ''
  if (/^Container\.asService$/.test(name) || /^\d+\/(tcp|udp)$/.test(name) || /^Service\.(start|up)/.test(name)) return 'service'
  if (name === 'Container.from') return /\/cache\/.*deps[:@]/.test(call) ? 'install' : 'setup'
  if (name === 'Container.publish') return 'publish'
  if (name === 'Container.withExec') return execPhase(call)
  if (name.startsWith('exec ')) return execPhase(name.slice(5))
  if (SETUP_NAMES.test(name)) return 'setup'
  const fn = MODULE_FN.exec(name)
  if (fn && !CORE_TYPES.test(name)) {
    if (/failsafe|deploy/i.test(fn[1])) return 'deploy' // every function of the failsafe module ships
    for (const [phase, re] of FN_RULES) if (re.test(fn[2])) return phase
    return null
  }
  return null
}

export function phaseOf(s: Span): Phase | null {
  const k = classify(s)
  return k === 'service' ? null : k
}

interface Leaf {
  phase: Phase
  start: number
  end: number
  cached: boolean
  failed: boolean
}

/**
 * Operations that carry meaning, each with a phase. A classified span whose
 * subtree holds more specific classified work defers to it (a 2 min module
 * call is not one "test" op when it contains install + test execs); unclassified
 * spans inherit the nearest classified ancestor. Services never count.
 */
function leaves(roots: TraceNode[]): Leaf[] {
  const out: Leaf[] = []
  const hasClassified = (n: TraceNode): boolean =>
    n.children.some((c) => {
      const k = classify(c.span)
      return (k && k !== 'service') || hasClassified(c)
    })
  const walk = (n: TraceNode, inherited: Phase | null) => {
    const k = classify(n.span)
    if (k === 'service') return
    const phase = k ?? inherited
    if (phase && !hasClassified(n)) {
      out.push({
        phase,
        start: n.span.offset_ms,
        end: n.span.offset_ms + Math.max(0, n.span.duration_ms),
        cached: !!n.span.cached,
        failed: n.span.status === 'error',
      })
      return
    }
    n.children.forEach((c) => walk(c, k ?? inherited))
  }
  roots.forEach((r) => walk(r, null))
  return out
}

function union(intervals: [number, number][]): number {
  const xs = intervals.filter(([a, b]) => b > a).sort((a, b) => a[0] - b[0])
  if (!xs.length) return 0
  let total = 0
  let [s, e] = xs[0]
  for (const [a, b] of xs.slice(1)) {
    if (a > e) {
      total += e - s
      s = a
      e = b
    } else if (b > e) e = b
  }
  return total + (e - s)
}

export interface PhaseStat {
  phase: Phase
  /** Union of the phase's operation intervals (wall time it covered). */
  ms: number
  ops: number
  cached: number
  failed: number
}

export function phaseStats(roots: TraceNode[]): PhaseStat[] {
  const ls = leaves(roots)
  return PHASES.flatMap((phase) => {
    const mine = ls.filter((l) => l.phase === phase)
    if (!mine.length) return []
    return [
      {
        phase,
        ms: union(mine.map((l) => [l.start, l.end])),
        ops: mine.length,
        cached: mine.filter((l) => l.cached).length,
        failed: mine.filter((l) => l.failed).length,
      },
    ]
  })
}

/** Sum stats from several traces (one per Dagger invocation / step). */
export function mergeStats(lists: PhaseStat[][]): PhaseStat[] {
  const acc = new Map<Phase, PhaseStat>()
  for (const list of lists)
    for (const s of list) {
      const a = acc.get(s.phase) ?? { phase: s.phase, ms: 0, ops: 0, cached: 0, failed: 0 }
      a.ms += s.ms
      a.ops += s.ops
      a.cached += s.cached
      a.failed += s.failed
      acc.set(s.phase, a)
    }
  return PHASES.flatMap((p) => (acc.has(p) ? [acc.get(p)!] : []))
}

export interface Segment {
  phase: Phase
  start: number
  end: number
}

/** Non-overlapping phase segments over time (the most important phase wins where they overlap). */
export function phaseTimeline(roots: TraceNode[]): Segment[] {
  const ls = leaves(roots).filter((l) => l.end - l.start >= 1)
  if (!ls.length) return []
  const cuts = [...new Set(ls.flatMap((l) => [l.start, l.end]))].sort((a, b) => a - b)
  const out: Segment[] = []
  for (let i = 0; i < cuts.length - 1; i++) {
    const a = cuts[i]
    const b = cuts[i + 1]
    const mid = (a + b) / 2
    let best: Phase | null = null
    for (const l of ls) if (l.start <= mid && l.end >= mid && (!best || PRIORITY[l.phase] > PRIORITY[best])) best = l.phase
    if (!best) continue
    const last = out[out.length - 1]
    if (last && last.phase === best && Math.abs(last.end - a) < 1) last.end = b
    else out.push({ phase: best, start: a, end: b })
  }
  return out
}

/**
 * The critical path: from the root that ends last, repeatedly follow the child
 * that ends last (ties → the longer one). Services are skipped: a database
 * container that lives for the whole run never "decides" when it ends.
 */
export function criticalPath(roots: TraceNode[]): Set<string> {
  const out = new Set<string>()
  const end = (n: TraceNode) => n.span.offset_ms + n.span.duration_ms
  const pick = (ns: TraceNode[]) =>
    ns.reduce<TraceNode | null>((best, n) => {
      if (classify(n.span) === 'service' || n.span.duration_ms <= 0) return best
      if (!best) return n
      const d = end(n) - end(best)
      return d > 0.5 || (Math.abs(d) <= 0.5 && n.span.duration_ms > best.span.duration_ms) ? n : best
    }, null)
  let cur = pick(roots)
  while (cur) {
    out.add(cur.span.span_id)
    const next = pick(cur.children)
    if (!next || end(cur) - end(next) > Math.max(400, cur.span.duration_ms * 0.2)) break
    cur = next
  }
  return out
}

/** The longest single executed operation (what to optimise first). */
export function slowestOp(roots: TraceNode[]): { span: Span; phase: Phase | null } | null {
  let best: TraceNode | null = null
  const walk = (n: TraceNode) => {
    const k = classify(n.span)
    if (k === 'service') return
    const leafy = n.span.name === 'Container.withExec' || n.span.name === 'Container.from' || n.span.name === 'Container.publish'
    if (leafy && !n.span.cached && (!best || n.span.duration_ms > best.span.duration_ms)) best = n
    n.children.forEach(walk)
  }
  roots.forEach(walk)
  const b = best as TraceNode | null
  return b ? { span: b.span, phase: phaseOf(b.span) } : null
}

/** A readable label for an exec / image op: the command or image, trimmed. */
export function opLabel(s: Span): string {
  const call = (s.call ?? '').trim()
  if (s.name === 'Container.from') return `pull ${call.replace(/^"|"$/g, '').replace(/@sha256:.*/, '')}`
  if (s.name === 'Container.withExec') {
    return execText(call)
      .split('\n')
      .map((l) => l.trim())
      .filter((l) => l && !/^set -[euxo]/.test(l))
      .join(' && ')
      .slice(0, 160)
  }
  return s.name
}

// ----------------------------------------------------------------- traces ↔ steps

/**
 * Pair each Dagger trace with the Woodpecker step that ran it: steps in one
 * workflow often run in parallel, so match on both ends of the interval.
 */
export function matchTraces(steps: Step[], traces: Trace[]): Map<number, Trace> {
  const out = new Map<number, Trace>()
  const cands: { step: Step; trace: Trace; score: number }[] = []
  for (const st of steps) {
    if (!st.started) continue
    const a = Date.parse(st.started)
    const b = st.finished ? Date.parse(st.finished) : Date.now()
    for (const t of traces) {
      const ta = Date.parse(t.start)
      const tb = ta + t.duration_ms
      if (ta < a - 5_000 || ta > b + 2_000) continue
      cands.push({ step: st, trace: t, score: Math.abs(ta - a) + Math.abs(tb - b) })
    }
  }
  cands.sort((x, y) => x.score - y.score)
  const used = new Set<string>()
  for (const c of cands) {
    if (out.has(c.step.id) || used.has(c.trace.trace_id)) continue
    out.set(c.step.id, c.trace)
    used.add(c.trace.trace_id)
  }
  return out
}
