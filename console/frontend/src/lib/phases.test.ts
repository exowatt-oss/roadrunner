import { describe, expect, it } from 'vitest'

import type { Span, Step, Trace } from '@/api/types'

import { classify, criticalPath, execPhase, matchTraces, opLabel, phaseStats, phaseTimeline, slowestOp } from './phases'
import { buildTree } from './trace'

function span(id: string, parent: string | null, name: string, offset: number, dur: number, extra: Partial<Span> = {}): Span {
  return {
    span_id: id,
    parent_id: parent,
    name,
    offset_ms: offset,
    duration_ms: dur,
    status: 'ok',
    cached: false,
    internal: false,
    passthrough: false,
    encapsulate: false,
    encapsulated: false,
    canceled: false,
    attributes: {},
    events: [],
    ...extra,
  }
}

// Shaped like a real reports#25 backend trace (ci-dagger python-uv + a minio service).
const SPANS: Span[] = [
  span('root', null, 'backend --src=. --sha=b6c3', 0, 134785),
  span('conn', 'root', 'connect', 0, 14),
  span('ws', 'root', 'load workspace: .', 14, 391),
  span('fn', 'root', 'ReportsCi.backend', 507, 134144, { call: '"b6c3"' }),
  span('pg', 'fn', 'Container.from', 742, 282, { call: '"postgres:18-alpine"' }),
  span('py', 'fn', 'Container.from', 1694, 14169, { call: '"python:3.12-slim-bookworm"' }),
  span('apt', 'fn', 'Container.withExec', 15863, 0, {
    cached: true,
    call: '["sh", "-c", "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq build-essential…"]',
  }),
  span('run', 'fn', 'Container.withExec', 15936, 117539, {
    call: '["bash", "-c", "set -euo pipefail\\nuv sync --frozen && bash ../scripts/ci.sh…"]',
  }),
  span('svc', 'fn', 'Container.asService', 15940, 118838, { call: 'args: ["server", "/data"]' }),
  span('sql', 'fn', 'Container.withExec', 133479, 1150, { call: '["sh", "-c", "psql \\"$PG_ADMIN_URL\\""]' }),
]

describe('classify', () => {
  it('sorts execs by what the command does', () => {
    expect(execPhase('["bash", "-c", "set -euo pipefail\\nnpm run \'build\'"]')).toBe('build')
    expect(execPhase('["bash", "-c", "set -euo pipefail\\nnpm run \'test\'"]')).toBe('test')
    expect(execPhase('["npm", "ci"]')).toBe('install')
    expect(execPhase('["sh", "-c", "apt-get update && apt-get install -y build-essential"]')).toBe('install')
    expect(execPhase('["sh", "-c", "uv sync --frozen && uv run pytest"]')).toBe('test')
    expect(execPhase('["sh", "-c", "uv sync --frozen && bash ../scripts/ci.sh"]')).toBe('test')
    expect(execPhase('["cdk", "deploy", "--all"]')).toBe('deploy')
    expect(execPhase('["aws", "ssm", "send-command"]')).toBe('deploy')
    expect(execPhase('["echo", "hi"]')).toBeNull()
  })

  it('treats module functions by name, services as services, dep-cache pulls as install', () => {
    expect(classify(span('a', null, 'Ci.deployProvisioning', 0, 1))).toBe('deploy')
    expect(classify(span('a', null, 'Ci.ecrPublish', 0, 1))).toBe('publish')
    expect(classify(span('a', null, 'Ci.npm', 0, 1))).toBeNull()
    expect(classify(span('a', null, 'Container.withEnvVariable', 0, 1))).toBeNull()
    expect(classify(span('a', null, 'Container.asService', 0, 1))).toBe('service')
    expect(classify(span('a', null, 'Container.from', 0, 1, { call: '"registry.example.com/cache/reports/deps:npm-node22-7"' }))).toBe('install')
    expect(classify(span('a', null, 'Container.from', 0, 1, { call: '"busybox:1.37.0"' }))).toBe('setup')
    expect(classify(span('a', null, 'connect', 0, 1))).toBe('setup')
    expect(classify(span('a', null, 'CiFailsafe.provisioning', 0, 1))).toBe('deploy')
    expect(classify(span('a', null, 'CiFailsafe.repoStatus', 0, 1))).toBe('deploy')
  })
})

describe('phases', () => {
  const roots = buildTree(SPANS, { showInternal: false })

  it('attributes wall time per phase and never counts the service', () => {
    const stats = phaseStats(roots)
    const by = Object.fromEntries(stats.map((s) => [s.phase, s]))
    expect(by.test.ms).toBe(117539)
    expect(by.install.cached).toBe(1)
    // setup = connect + workspace + both pulls + psql (pulls overlap nothing here)
    expect(by.setup.ms).toBe(14 + 391 + 282 + 14169 + 1150)
    expect(stats.map((s) => s.phase)).not.toContain('service')
  })

  it('draws a non-overlapping timeline', () => {
    const tl = phaseTimeline(roots)
    for (let i = 1; i < tl.length; i++) expect(tl[i].start).toBeGreaterThanOrEqual(tl[i - 1].end)
    expect(tl.find((s) => s.phase === 'test')).toMatchObject({ start: 15936, end: 133475 })
  })

  it('follows the critical path past the long-lived service', () => {
    const cp = criticalPath(roots)
    expect(cp.has('root')).toBe(true)
    expect(cp.has('fn')).toBe(true)
    expect(cp.has('sql')).toBe(true)
    expect(cp.has('svc')).toBe(false)
  })

  it('names the slowest executed operation', () => {
    const op = slowestOp(roots)
    expect(op?.span.span_id).toBe('run')
    expect(opLabel(op!.span)).toBe('uv sync --frozen && bash ../scripts/ci.sh…')
    expect(opLabel(SPANS[5])).toBe('pull python:3.12-slim-bookworm')
  })
})

describe('matchTraces', () => {
  const step = (id: number, name: string, a: number, b: number): Step => ({
    id,
    name,
    state: 'success',
    started: new Date(a * 1000).toISOString(),
    finished: new Date(b * 1000).toISOString(),
  })
  const trace = (id: string, a: number, ms: number): Trace => ({
    trace_id: id,
    start: new Date(a * 1000 + 400).toISOString(),
    duration_ms: ms,
    services: [],
    resource: {},
    spans: [],
    truncated: false,
  })

  it('pairs parallel steps with their traces by both interval ends', () => {
    const steps = [step(1, 'backend', 146, 281), step(2, 'client', 146, 164), step(3, 'frontend', 146, 174)]
    const traces = [trace('fe', 146, 27672), trace('be', 146, 134785), trace('cl', 146, 18119)]
    const m = matchTraces(steps, traces)
    expect(m.get(1)?.trace_id).toBe('be')
    expect(m.get(2)?.trace_id).toBe('cl')
    expect(m.get(3)?.trace_id).toBe('fe')
  })
})
