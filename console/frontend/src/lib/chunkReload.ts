// Stale-chunk recovery. Every page but Now is a lazy chunk with a content hash in its name, and
// each deploy replaces frontend/dist wholesale. A tab opened before a deploy still asks for the
// old hashes. They 404, or redirect to SSO once the session has expired, so the dynamic
// import() rejects and the navigation dies until a manual refresh. The fix is one guarded full
// reload of the target URL: the fresh index.html (served no-cache) points at the new chunks.
// A second failure inside the guard window surfaces the error (RouteError offers Reload)
// instead of looping.

const KEY = 'roadrunner_chunk_reload'
/** One automatic reload per window; a failure that persists after it is a real error. */
export const RELOAD_WINDOW_MS = 60_000

/** Browser wording for a failed dynamic import / preload (Chrome, Firefox, Safari, Vite). */
const CHUNK_ERROR =
  /Failed to fetch dynamically imported module|error loading dynamically imported module|Importing a module script failed|Unable to preload CSS|Loading (CSS )?chunk [\w-]+ failed|ChunkLoadError|is not a valid JavaScript MIME type/i

export function isChunkLoadError(err: unknown): boolean {
  if (!err) return false
  const text = err instanceof Error ? `${err.name}: ${err.message}` : String(err)
  return CHUNK_ERROR.test(text)
}

function lastReload(): number {
  try {
    return Number(sessionStorage.getItem(KEY)) || 0
  } catch {
    return 0
  }
}

/**
 * Full-page load of `target` (default: the current URL, which react-router has already moved
 * to the page being opened) unless a guarded reload happened in the last RELOAD_WINDOW_MS.
 * Returns whether it navigated.
 */
export function reloadOnce(target: string = window.location.href, now: number = Date.now()): boolean {
  if (now - lastReload() < RELOAD_WINDOW_MS) return false
  try {
    sessionStorage.setItem(KEY, String(now))
  } catch {
    return false // no storage → no guard → never auto-reload (it could loop)
  }
  window.location.assign(target)
  return true
}

/** Never settles: keeps the Suspense skeleton up while the browser loads the new page. */
const pending = <T,>() => new Promise<T>(() => {})

/**
 * Wrap a route-page loader. A rejected import does one guarded reload; a second one (or one
 * inside the window) rethrows so the route error element can show it. Vite's preload helper
 * resolves to `undefined` when a `vite:preloadError` listener called preventDefault, treated
 * the same way.
 */
export function withChunkReload<M>(load: () => Promise<M>): () => Promise<M> {
  return () =>
    load().then(
      (m) => {
        if (m === undefined || m === null) {
          if (reloadOnce()) return pending<M>()
          throw new Error('Failed to fetch dynamically imported module (empty module)')
        }
        return m
      },
      (err: unknown) => {
        if (reloadOnce()) return pending<M>()
        throw err
      },
    )
}
