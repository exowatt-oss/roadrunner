import { useEffect, useRef, useState } from 'react'
import { NavLink, Outlet, useLocation } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import {
  ChartColumn,
  Cpu,
  FolderGit2,
  GitCompareArrows,
  LogOut,
  Monitor,
  Moon,
  Radio,
  Scale,
  ShieldHalf,
  Sun,
  Timer,
  Workflow,
  X,
  type LucideIcon,
} from 'lucide-react'

import { fetchApi } from '@/api/client'
import { logout, useOutage } from '@/api/hooks'
import type { UpstreamStatus } from '@/api/types'
import { RoadrunnerMark } from '@/components/Logo'
import { QueryErrors } from '@/components/QueryErrors'
import { StatusDot } from '@/components/status'
import { ShellContext } from '@/components/ui'
import { useAuth } from '@/lib/auth'
import { cn } from '@/lib/format'
import { prefetchPath, prefetchSidebarPages } from '@/lib/pages'
import type { Tone } from '@/lib/status'
import { useTheme, type ThemeChoice } from '@/lib/theme'

const NAV: { to: string; label: string; end: boolean; icon: LucideIcon; also?: RegExp }[] = [
  { to: '/', label: 'Now', end: true, icon: Radio },
  { to: '/runs', label: 'Runs', end: false, icon: Workflow, also: /^\/pipelines\// },
  { to: '/repos', label: 'Repositories', end: false, icon: FolderGit2 },
  { to: '/outage', label: 'Failsafe', end: false, icon: ShieldHalf },
  { to: '/vs-actions', label: 'vs Actions', end: false, icon: Scale },
]

/** Reports over the collector's history (Postgres), grouped under their own label. */
const ANALYTICS: { to: string; label: string; end: boolean; icon: LucideIcon }[] = [
  { to: '/timing', label: 'Timing', end: false, icon: Timer },
  { to: '/lanes', label: 'GHA vs Woodpecker', end: false, icon: GitCompareArrows },
  { to: '/fleet', label: 'Fleet table', end: false, icon: ChartColumn },
  { to: '/engine', label: 'Engine health', end: false, icon: Cpu },
]

const navCls = ({ isActive }: { isActive: boolean }) =>
  cn(
    'group flex h-8 items-center gap-2.5 rounded-md px-2 text-[13px] transition-colors duration-100',
    isActive ? 'bg-selected font-medium text-fg' : 'text-fg-2 hover:bg-hover hover:text-fg',
  )

function initials(s: string): string {
  const parts = s.replace(/@.*/, '').split(/[\s._-]+/).filter(Boolean)
  return ((parts[0]?.[0] ?? '') + (parts[1]?.[0] ?? '')).toUpperCase() || '?'
}

const SOURCE_TONE: Record<string, Tone> = { connected: 'ok', demo: 'warn', error: 'fail', unconfigured: 'idle' }

function useSources() {
  return useQuery({
    queryKey: ['status'],
    queryFn: () => fetchApi<UpstreamStatus[]>('/status'),
    refetchInterval: 30_000,
  })
}

/** The four CI sources, one quiet row each; trouble is the only thing that pops. */
function Sources() {
  const { data } = useSources()
  return (
    <div className="px-2">
      <div className="flex h-7 items-center px-2 text-[12px] font-medium text-subtle">Sources</div>
      <ul className="space-y-px">
        {(data ?? []).map((u) => {
          const tone = SOURCE_TONE[u.state] ?? 'idle'
          const bad = u.state === 'error' || u.state === 'unconfigured'
          return (
            <li
              key={u.key}
              className="flex h-7 items-center gap-2.5 rounded-md px-2 text-[12.5px]"
              title={u.detail ? `${u.label}: ${u.detail}` : `${u.label}: ${u.state}`}
            >
              <StatusDot tone={tone} className="mx-[3px]" />
              <span className={cn('min-w-0 flex-1 truncate', bad ? 'text-fg' : 'text-muted')}>{u.label}</span>
              <span className={cn('tabular shrink-0 text-[11.5px]', bad ? 'text-fail-ink' : 'text-subtle')}>
                {u.state === 'connected'
                  ? u.latency_ms != null
                    ? `${u.latency_ms} ms`
                    : ''
                  : u.state === 'demo'
                    ? 'sample'
                    : u.state === 'unconfigured'
                      ? 'not set'
                      : 'down'}
              </span>
            </li>
          )
        })}
        {!data &&
          [0, 1, 2, 3].map((i) => (
            <li key={i} className="flex h-7 items-center px-2">
              <span className="h-2 w-28 animate-pulse rounded bg-selected" />
            </li>
          ))}
      </ul>
    </div>
  )
}

const THEME_NEXT: Record<ThemeChoice, ThemeChoice> = { system: 'light', light: 'dark', dark: 'system' }
const THEME_ICON: Record<ThemeChoice, LucideIcon> = { system: Monitor, light: Sun, dark: Moon }
const THEME_LABEL: Record<ThemeChoice, string> = { system: 'System theme', light: 'Light theme', dark: 'Dark theme' }

function UserFooter() {
  const { user } = useAuth()
  const { choice, setChoice } = useTheme()
  const ThemeIcon = THEME_ICON[choice]
  const iconBtn =
    'inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-muted transition-colors hover:bg-hover hover:text-fg'
  return (
    <div className="flex items-center gap-2.5 border-t border-border px-3 py-2.5">
      {user ? (
        <>
          {user.picture ? (
            <img src={user.picture} alt="" className="h-7 w-7 shrink-0 rounded-full" referrerPolicy="no-referrer" />
          ) : (
            <span
              className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-selected text-[11px] font-semibold text-fg-2"
              aria-hidden
            >
              {initials(user.name ?? user.email)}
            </span>
          )}
          <div className="min-w-0 flex-1 leading-tight">
            <div className="truncate text-[12.5px] font-medium text-fg">{user.name ?? user.email.replace(/@.*/, '')}</div>
            <div className="truncate text-[11.5px] text-subtle">{user.email}</div>
          </div>
        </>
      ) : (
        <div className="flex-1" />
      )}
      <button
        type="button"
        className={iconBtn}
        onClick={() => setChoice(THEME_NEXT[choice])}
        title={`${THEME_LABEL[choice]}: switch to ${THEME_LABEL[THEME_NEXT[choice]].toLowerCase()}`}
        aria-label={`${THEME_LABEL[choice]}; switch theme`}
      >
        <ThemeIcon className="h-4 w-4" aria-hidden />
      </button>
      {user?.auth_mode === 'forwarded' && (
        <button type="button" onClick={() => void logout()} title="Sign out" className={iconBtn}>
          <LogOut className="h-4 w-4" aria-hidden />
          <span className="sr-only">Sign out</span>
        </button>
      )}
    </div>
  )
}

function Sidebar({ onClose }: { onClose?: () => void }) {
  const { pathname } = useLocation()
  const outage = useOutage()
  const failsafe = !!outage.data?.configured && outage.data.lane === 'woodpecker'
  const tripped = !!outage.data?.configured && !failsafe && outage.data.tripped
  const sources = useSources()
  const demo = sources.data?.some((u) => u.state === 'demo')
  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex h-12 shrink-0 items-center gap-2.5 px-4">
        <NavLink to="/" onClick={onClose} className="flex min-w-0 items-center gap-2.5" aria-label="Roadrunner home">
          <RoadrunnerMark className="h-[22px] w-[22px]" title="" />
          <span className="text-[14px] font-semibold tracking-[-0.01em] text-fg">Roadrunner</span>
        </NavLink>
        {demo && (
          <span className="ml-auto rounded-[5px] bg-warn-soft px-1.5 py-px text-[11px] font-medium text-warn-ink">
            Sample data
          </span>
        )}
        {onClose && (
          <button
            type="button"
            onClick={onClose}
            className="ml-auto inline-flex h-7 w-7 items-center justify-center rounded-md text-muted hover:bg-hover hover:text-fg"
            aria-label="Close navigation"
          >
            <X className="h-4 w-4" aria-hidden />
          </button>
        )}
      </div>

      <nav className="mt-1 space-y-px px-2" aria-label="Primary">
        {NAV.map((n) => (
          <NavLink
            key={n.to}
            to={n.to}
            end={n.end}
            onClick={onClose}
            onMouseEnter={() => prefetchPath(n.to)}
            onFocus={() => prefetchPath(n.to)}
            onTouchStart={() => prefetchPath(n.to)}
            className={({ isActive }) =>
              cn(
                'group flex h-8 items-center gap-2.5 rounded-md px-2 text-[13px] transition-colors duration-100',
                isActive || n.also?.test(pathname) ? 'bg-selected font-medium text-fg' : 'text-fg-2 hover:bg-hover hover:text-fg',
              )
            }
          >
            {({ isActive: active }) => {
              const isActive = active || !!n.also?.test(pathname)
              return (
              <>
                <n.icon
                  className={cn('h-4 w-4 shrink-0', isActive ? 'text-fg' : 'text-subtle group-hover:text-muted')}
                  strokeWidth={1.75}
                  aria-hidden
                />
                <span className="min-w-0 flex-1 truncate">{n.label}</span>
                {n.to === '/outage' && failsafe && (
                  <span className="inline-flex items-center gap-1.5 rounded-[5px] bg-warn-soft px-1.5 py-px text-[11px] font-medium text-warn-ink">
                    Failsafe
                  </span>
                )}
                {n.to === '/outage' && tripped && (
                  <span title="Watcher tripped" className="inline-flex">
                    <StatusDot tone="warn" />
                    <span className="sr-only">Watcher tripped</span>
                  </span>
                )}
              </>
              )
            }}
          </NavLink>
        ))}
      </nav>

      <div className="mt-5 px-2">
        <div className="flex h-7 items-center px-2 text-[12px] font-medium text-subtle">Insights</div>
        <nav className="space-y-px" aria-label="Analytics">
          {ANALYTICS.map((n) => (
            <NavLink
              key={n.to}
              to={n.to}
              end={n.end}
              onClick={onClose}
              onMouseEnter={() => prefetchPath(n.to)}
              onFocus={() => prefetchPath(n.to)}
              onTouchStart={() => prefetchPath(n.to)}
              className={navCls}
            >
              {({ isActive }) => (
                <>
                  <n.icon
                    className={cn('h-4 w-4 shrink-0', isActive ? 'text-fg' : 'text-subtle group-hover:text-muted')}
                    strokeWidth={1.75}
                    aria-hidden
                  />
                  <span className="min-w-0 flex-1 truncate">{n.label}</span>
                </>
              )}
            </NavLink>
          ))}
        </nav>
      </div>

      <div className="mt-5">
        <Sources />
      </div>

      <div className="mt-auto">
        <UserFooter />
      </div>
    </div>
  )
}

export default function App() {
  const [navOpen, setNavOpen] = useState(false)
  const location = useLocation()
  const mainRef = useRef<HTMLElement>(null)

  // Warm the sidebar's page chunks once the shell is idle: a click is then instant, and keeps
  // working after a deploy has replaced the hashed chunk files this tab was built against.
  useEffect(() => prefetchSidebarPages(), [])

  // New page → top of the scroll area.
  useEffect(() => {
    mainRef.current?.scrollTo({ top: 0 })
  }, [location.pathname])

  useEffect(() => {
    if (!navOpen) return
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setNavOpen(false)
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [navOpen])

  return (
    <ShellContext.Provider value={{ openNav: () => setNavOpen(true) }}>
      <div className="flex h-dvh w-full overflow-hidden bg-canvas text-fg">
        <aside className="hidden w-[240px] shrink-0 lg:block">
          <Sidebar />
        </aside>

        {navOpen && (
          <div className="fixed inset-0 z-50 lg:hidden" role="dialog" aria-modal="true" aria-label="Navigation">
            <div className="absolute inset-0 bg-overlay" onClick={() => setNavOpen(false)} />
            <div className="drawer-in absolute inset-y-0 left-0 w-[264px] max-w-[85vw] border-r border-border bg-canvas shadow-pop">
              <Sidebar onClose={() => setNavOpen(false)} />
            </div>
          </div>
        )}

        <main
          ref={mainRef}
          className="scroll-quiet relative min-w-0 flex-1 overflow-x-hidden overflow-y-auto bg-panel lg:my-2 lg:mr-2 lg:rounded-[10px] lg:border lg:border-border"
        >
          <Outlet />
          <QueryErrors />
        </main>
      </div>
    </ShellContext.Provider>
  )
}
