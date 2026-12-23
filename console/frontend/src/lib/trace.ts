import type { Span, SpanLog } from '@/api/types'

/**
 * Turn Tempo's flat span list into a Dagger-Cloud-style tree.
 *
 * Dagger UI hints honoured (dagger.io/ui.* attributes, decoded server-side):
 *   - internal / encapsulated → hidden unless "show internal" is on
 *   - passthrough             → the span itself is hidden; its children are
 *                               promoted to the nearest visible ancestor
 *   - encapsulate             → children start collapsed
 * Spans whose parent isn't in the trace become roots.
 */
export interface TraceNode {
  span: Span
  children: TraceNode[]
  depth: number
  /** This span or any visible descendant failed. */
  hasError: boolean
  /** Number of visible descendants. */
  size: number
}

export interface BuildOptions {
  showInternal: boolean
}

const byStart = (a: TraceNode, b: TraceNode) =>
  a.span.offset_ms - b.span.offset_ms || a.span.name.localeCompare(b.span.name)

export function buildTree(spans: Span[], opts: BuildOptions): TraceNode[] {
  const ids = new Set(spans.map((s) => s.span_id))
  const kids = new Map<string | null, Span[]>()
  for (const s of spans) {
    const parent = s.parent_id && ids.has(s.parent_id) ? s.parent_id : null
    const list = kids.get(parent) ?? []
    list.push(s)
    kids.set(parent, list)
  }

  const hidden = (s: Span) => !opts.showInternal && (s.internal || s.encapsulated)

  // Collect the visible children of `parentId`, flattening through
  // passthrough / hidden spans.
  const visibleChildren = (parentId: string | null, depth: number, seen: Set<string>): TraceNode[] => {
    const out: TraceNode[] = []
    for (const s of kids.get(parentId) ?? []) {
      if (seen.has(s.span_id)) continue // cycle guard against malformed traces
      seen.add(s.span_id)
      if (hidden(s)) continue
      if (s.passthrough && !opts.showInternal) {
        out.push(...visibleChildren(s.span_id, depth, seen))
        continue
      }
      const children = visibleChildren(s.span_id, depth + 1, seen)
      const node: TraceNode = {
        span: s,
        children,
        depth,
        hasError: s.status === 'error' || children.some((c) => c.hasError),
        size: children.reduce((n, c) => n + 1 + c.size, 0),
      }
      out.push(node)
    }
    return out.sort(byStart)
  }

  return visibleChildren(null, 0, new Set())
}

/** Default expansion: top two levels, encapsulating spans collapsed, error paths open. */
export function defaultExpanded(roots: TraceNode[]): Set<string> {
  const open = new Set<string>()
  const walk = (n: TraceNode) => {
    const shallow = n.depth < 2 && !n.span.encapsulate
    if (n.children.length && (shallow || n.hasError)) open.add(n.span.span_id)
    n.children.forEach(walk)
  }
  roots.forEach(walk)
  return open
}

export interface Row {
  node: TraceNode
  depth: number
}

export function flatten(roots: TraceNode[], expanded: Set<string>): Row[] {
  const rows: Row[] = []
  const walk = (n: TraceNode) => {
    rows.push({ node: n, depth: n.depth })
    if (expanded.has(n.span.span_id)) n.children.forEach(walk)
  }
  roots.forEach(walk)
  return rows
}

export function allIds(roots: TraceNode[]): Set<string> {
  const out = new Set<string>()
  const walk = (n: TraceNode) => {
    if (n.children.length) out.add(n.span.span_id)
    n.children.forEach(walk)
  }
  roots.forEach(walk)
  return out
}

export function findNode(roots: TraceNode[], id: string | null): TraceNode | null {
  if (!id) return null
  for (const r of roots) {
    if (r.span.span_id === id) return r
    const hit = findNode(r.children, id)
    if (hit) return hit
  }
  return null
}

/** Span ids of `node` and all its descendants (across hidden spans too). */
export function subtreeIds(spans: Span[], rootId: string): Set<string> {
  const kids = new Map<string, string[]>()
  for (const s of spans) {
    if (!s.parent_id) continue
    const list = kids.get(s.parent_id) ?? []
    list.push(s.span_id)
    kids.set(s.parent_id, list)
  }
  const out = new Set<string>([rootId])
  const stack = [rootId]
  while (stack.length) {
    const id = stack.pop()!
    for (const c of kids.get(id) ?? []) {
      if (!out.has(c)) {
        out.add(c)
        stack.push(c)
      }
    }
  }
  return out
}

/** Logs belonging to a span's subtree (Dagger "rolls up" child output). */
export function logsFor(logs: SpanLog[], ids: Set<string>): SpanLog[] {
  return logs.filter((l) => l.span_id && ids.has(l.span_id))
}

export interface TraceStats {
  spans: number
  cached: number
  executed: number
  failed: number
}

/**
 * Counts over the spans the tree actually shows. Dagger hides internal and
 * encapsulated work (an image resolve's 401 auth challenge, a probe that
 * "fails" by design); counting those as failures would paint a green run red.
 */
export function traceStats(roots: TraceNode[]): TraceStats {
  let cached = 0
  let failed = 0
  let counted = 0
  const walk = (n: TraceNode) => {
    counted += 1
    if (n.span.cached) cached += 1
    if (n.span.status === 'error') failed += 1
    n.children.forEach(walk)
  }
  roots.forEach(walk)
  return { spans: counted, cached, executed: counted - cached, failed }
}
