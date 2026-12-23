import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import type { Span, Trace } from '@/api/types'

import { Waterfall } from './Waterfall'

const base = {
  status: 'ok' as const,
  cached: false,
  internal: false,
  passthrough: false,
  encapsulate: false,
  encapsulated: false,
  canceled: false,
  attributes: {},
  events: [],
}

const spans: Span[] = [
  { ...base, span_id: 'r', parent_id: null, name: 'dagger call ci', offset_ms: 0, duration_ms: 60_000 },
  { ...base, span_id: 'c', parent_id: 'r', name: 'exec npm ci', offset_ms: 100, duration_ms: 400, cached: true },
  {
    ...base,
    span_id: 't',
    parent_id: 'r',
    name: 'exec vitest',
    offset_ms: 600,
    duration_ms: 50_000,
    status: 'error',
    status_message: 'exit code: 1',
  },
]

const trace: Trace = {
  trace_id: 'abc',
  start: '2026-10-05T12:00:00Z',
  duration_ms: 60_000,
  services: ['dagger-woodpecker'],
  resource: {},
  spans,
  truncated: false,
}

describe('Waterfall', () => {
  it('renders the tree, opens on the failing span, and shows its output', () => {
    render(
      <Waterfall
        trace={trace}
        logs={[{ span_id: 't', text: 'AssertionError: boom', offset_ms: 700, stream: 'stderr' }]}
        logsLoading={false}
        live={false}
      />,
    )
    expect(screen.getAllByRole('treeitem')).toHaveLength(3)
    expect(screen.getAllByText('cached').length).toBeGreaterThan(0)
    // Failing leaf is preselected → its error and logs are visible.
    expect(screen.getByText('exit code: 1')).toBeInTheDocument()
    expect(screen.getByText('AssertionError: boom')).toBeInTheDocument()

    fireEvent.click(screen.getByText('Collapse'))
    expect(screen.getAllByRole('treeitem')).toHaveLength(1)
  })
})
