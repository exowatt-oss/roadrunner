import { describe, expect, it } from 'vitest'

import type { Span, SpanLog } from '@/api/types'

import { buildTree, defaultExpanded, flatten, logsFor, subtreeIds, traceStats } from './trace'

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

const SPANS: Span[] = [
  span('root', null, 'dagger call ci', 0, 1000),
  span('b', 'root', 'Ci.build', 500, 400),
  span('a', 'root', 'Ci.test', 100, 800, { status: 'error' }),
  span('a1', 'a', 'exec npm ci', 110, 5, { cached: true }),
  span('pt', 'a', 'passthrough wrapper', 120, 700, { passthrough: true }),
  span('a2', 'pt', 'exec vitest', 130, 690, { status: 'error' }),
  span('int', 'b', 'buildkit solve', 510, 380, { internal: true }),
  span('orphan', 'missing-parent', 'late span', 950, 10),
]

describe('buildTree', () => {
  it('orders by start, promotes passthrough children, hides internal, roots orphans', () => {
    const roots = buildTree(SPANS, { showInternal: false })
    expect(roots.map((r) => r.span.span_id)).toEqual(['root', 'orphan'])
    const root = roots[0]
    expect(root.children.map((c) => c.span.name)).toEqual(['Ci.test', 'Ci.build'])
    const test = root.children[0]
    expect(test.children.map((c) => c.span.span_id)).toEqual(['a1', 'a2'])
    expect(test.children[1].depth).toBe(2)
    expect(root.children[1].children).toHaveLength(0)
    expect(root.hasError).toBe(true)
    expect(root.size).toBe(4)
  })

  it('shows everything when internal spans are on', () => {
    const roots = buildTree(SPANS, { showInternal: true })
    const test = roots[0].children[0]
    expect(test.children.map((c) => c.span.span_id)).toEqual(['a1', 'pt'])
    expect(roots[0].children[1].children[0].span.span_id).toBe('int')
  })

  it('survives a parent cycle', () => {
    const cyc = [span('x', 'y', 'x', 0, 1), span('y', 'x', 'y', 0, 1)]
    expect(() => buildTree(cyc, { showInternal: true })).not.toThrow()
  })
})

describe('expansion + flatten', () => {
  it('opens top levels and error paths', () => {
    const roots = buildTree(SPANS, { showInternal: false })
    const open = defaultExpanded(roots)
    expect(open.has('root')).toBe(true)
    expect(open.has('a')).toBe(true)
    const rows = flatten(roots, open)
    expect(rows.map((r) => r.node.span.span_id)).toEqual(['root', 'a', 'a1', 'a2', 'b', 'orphan'])
    expect(flatten(roots, new Set()).map((r) => r.node.span.span_id)).toEqual(['root', 'orphan'])
  })
})

describe('logs + stats', () => {
  it('rolls up logs across hidden descendants', () => {
    const ids = subtreeIds(SPANS, 'a')
    expect([...ids].sort()).toEqual(['a', 'a1', 'a2', 'pt'])
    const logs: SpanLog[] = [
      { span_id: 'a2', text: 'FAIL' },
      { span_id: 'b', text: 'build' },
      { span_id: null, text: 'nobody' },
    ]
    expect(logsFor(logs, ids).map((l) => l.text)).toEqual(['FAIL'])
  })

  it('counts what the tree shows: no internal or passthrough spans', () => {
    const roots = buildTree(SPANS, { showInternal: false })
    // root, Ci.test, exec npm ci, exec vitest, Ci.build, orphan
    expect(traceStats(roots)).toEqual({ spans: 6, cached: 1, executed: 5, failed: 2 })
  })

  it('ignores failures hidden inside encapsulated work (green run stays green)', () => {
    const spans = [
      span('r', null, 'ci', 0, 100),
      span('from', 'r', 'Container.from', 1, 10),
      span('res', 'from', 'resolving docker.io/library/node', 1, 9, { encapsulate: true, encapsulated: true }),
      span('head', 'res', 'HTTP HEAD', 2, 1, { status: 'error' }),
    ]
    const roots = buildTree(spans, { showInternal: false })
    expect(traceStats(roots).failed).toBe(0)
    expect(roots[0].hasError).toBe(false)
  })
})
