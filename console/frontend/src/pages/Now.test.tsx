import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { useFleetNow, type Attention, type NowOut } from '@/api/console'

import { NowPage } from './Now'

vi.mock('@/api/console', () => ({ useFleetNow: vi.fn() }))
vi.mock('@/api/engines', () => ({ useEngines: () => ({ data: undefined }) }))
vi.mock('@/api/hooks', () => ({ useOutage: () => ({ data: undefined }) }))

/** jsdom's storage is shadowed by Node's own (unconfigured) localStorage on newer Nodes; use a plain one. */
function memoryStorage(): Storage {
  const m = new Map<string, string>()
  return {
    get length() {
      return m.size
    },
    clear: () => m.clear(),
    getItem: (k) => m.get(k) ?? null,
    key: (i) => [...m.keys()][i] ?? null,
    removeItem: (k) => void m.delete(k),
    setItem: (k, v) => void m.set(k, String(v)),
  }
}

const red = (n: number): Attention => ({
  severity: 'warning',
  key: `red:${n}:${n + 100}`,
  title: `repo-${n}: main is red`,
  detail: `#${n + 100} failure · fix it`,
  route: `/pipelines/${n}/${n + 100}`,
  at: new Date(Date.now() - n * 60_000).toISOString(),
  repo_id: n,
  repo: `acme-org/repo-${n}`,
  number: n + 100,
})

function now(attention: Attention[], failing: Attention[]): NowOut {
  return {
    generated_at: new Date().toISOString(),
    configured: true,
    slots: { cap: 4, running: 0, pending: 0, waiting_on_deps: 0, paused: false },
    live: [],
    attention,
    failing,
    repos: [],
    activity: [],
    today: {},
    pulse: [],
    problems: [],
  }
}

function renderPage(d: NowOut) {
  vi.mocked(useFleetNow).mockReturnValue({ data: d } as never)
  return render(
    <MemoryRouter>
      <NowPage />
    </MemoryRouter>,
  )
}

beforeEach(() => vi.stubGlobal('localStorage', memoryStorage()))

describe('NowPage: system attention vs failing builds', () => {
  it('lists failing builds calmly, capped at 8, and marks them read per browser', () => {
    const items = Array.from({ length: 10 }, (_, i) => red(i + 1))
    const { container } = renderPage(now([], items))
    expect(screen.getByRole('heading', { level: 2, name: '10 repos red on main' })).toHaveClass('text-fg')
    expect(screen.queryByRole('region', { name: 'Needs attention' })).toBeNull()
    const sec = screen.getByRole('region', { name: 'Failing builds' })
    expect(within(sec).getAllByRole('link')).toHaveLength(8)
    fireEvent.click(within(sec).getByRole('button', { name: 'Show all 10' }))
    expect(within(sec).getAllByRole('link')).toHaveLength(10)
    fireEvent.click(within(sec).getByRole('button', { name: 'Mark repo-1 #101 read' }))
    expect(screen.getByRole('heading', { level: 2, name: '9 repos red on main' })).toBeInTheDocument()
    expect(JSON.parse(localStorage.getItem('roadrunner.failing.read') ?? '')).toEqual(['red:1:101'])
    fireEvent.click(within(sec).getByRole('button', { name: 'Show read (1)' }))
    expect(within(sec).getByRole('button', { name: 'Mark repo-1 #101 unread' })).toBeInTheDocument()
    fireEvent.click(within(sec).getByRole('button', { name: 'Hide read' }))
    fireEvent.click(within(sec).getByRole('button', { name: /Mark all read/ }))
    expect(screen.getByRole('heading', { level: 2, name: 'All quiet' })).toBeInTheDocument()
    expect(sec).toHaveTextContent('All failing builds marked read')
    fireEvent.click(within(sec).getByRole('button', { name: 'Show 10 read' }))
    expect(within(sec).getAllByRole('link')).toHaveLength(10)
    expect(container.innerHTML).not.toMatch(/border-l/)
  })

  it('only a critical system item turns the headline red; no colored row borders', () => {
    const warn: Attention = { severity: 'warning', key: 'paused', title: 'Woodpecker queue is paused' }
    const crit: Attention = { severity: 'critical', key: 'engine-down', title: 'Dagger engine is not running' }
    const { unmount, container } = renderPage(now([warn], [red(1)]))
    expect(screen.getByRole('heading', { level: 2, name: '1 thing needs attention' })).toHaveClass('text-fg')
    expect(screen.getByRole('region', { name: 'Needs attention' })).toHaveTextContent('Woodpecker queue is paused')
    expect(container.innerHTML).not.toMatch(/border-l/)
    unmount()
    renderPage(now([crit, warn], []))
    expect(screen.getByRole('heading', { level: 2, name: '2 things need attention' })).toHaveClass('text-fail-ink')
    expect(screen.queryByRole('region', { name: 'Failing builds' })).toBeNull()
  })
})
