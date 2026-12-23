// Route-page chunk loaders, shared by the router (lazy pages) and the sidebar (prefetch).
// Kept out of router.tsx so App.tsx can prefetch without importing the router (a cycle).
import { withChunkReload } from '@/lib/chunkReload'

export const loaders = {
  compare: () => import('@/pages/Compare'),
  engine: () => import('@/pages/Engine'),
  fleet: () => import('@/pages/Fleet'),
  lanes: () => import('@/pages/Lanes'),
  outage: () => import('@/pages/Outage'),
  repo: () => import('@/pages/Repo'),
  repos: () => import('@/pages/Repos'),
  runs: () => import('@/pages/Runs'),
  runStory: () => import('@/pages/RunStory'),
  timing: () => import('@/pages/Timing'),
} as const

export type PageKey = keyof typeof loaders

/** Loader for a route page, with the one-shot stale-chunk reload. */
export type PageModule<K extends PageKey> = Awaited<ReturnType<(typeof loaders)[K]>>

export const pageLoader = <K extends PageKey>(key: K): (() => Promise<PageModule<K>>) =>
  withChunkReload(loaders[key] as () => Promise<PageModule<K>>)

/** Sidebar targets → the chunk that page needs. */
const BY_PATH: Record<string, PageKey> = {
  '/runs': 'runs',
  '/repos': 'repos',
  '/outage': 'outage',
  '/vs-actions': 'compare',
  '/timing': 'timing',
  '/lanes': 'lanes',
  '/fleet': 'fleet',
  '/engine': 'engine',
}

const started = new Set<PageKey>()

/**
 * Start loading a page chunk (sidebar hover/focus, idle warm-up). The browser caches the module,
 * so the later lazy() import resolves at once, even after a deploy has removed the file. A failure
 * is ignored here: the click retries through the guarded loader.
 */
export function prefetchPage(key: PageKey): void {
  if (started.has(key)) return
  started.add(key)
  loaders[key]().catch(() => started.delete(key))
}

export function prefetchPath(path: string): void {
  const key = BY_PATH[path]
  if (key) prefetchPage(key)
}

/** Warm every sidebar page once the browser is idle, a few at a time. */
export function prefetchSidebarPages(): () => void {
  const keys = [...new Set(Object.values(BY_PATH))]
  let cancelled = false
  type IdleWindow = Window & { requestIdleCallback?: (cb: () => void, o?: { timeout: number }) => number }
  const idle = (cb: () => void) => {
    const w = window as IdleWindow
    if (w.requestIdleCallback) w.requestIdleCallback(cb, { timeout: 3_000 })
    else setTimeout(cb, 200)
  }
  const next = () => {
    if (cancelled) return
    const batch = keys.splice(0, 3)
    if (!batch.length) return
    batch.forEach(prefetchPage)
    idle(next)
  }
  const t = setTimeout(() => idle(next), 2_500)
  return () => {
    cancelled = true
    clearTimeout(t)
  }
}

/** Test hook. */
export function _resetPrefetch(): void {
  started.clear()
}
