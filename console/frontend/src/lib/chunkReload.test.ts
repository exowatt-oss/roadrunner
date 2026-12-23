import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { RELOAD_WINDOW_MS, isChunkLoadError, reloadOnce, withChunkReload } from './chunkReload'

const HREF = 'https://ci.example.com/fleet?days=7'
let assign: ReturnType<typeof vi.fn>

beforeEach(() => {
  sessionStorage.clear()
  assign = vi.fn()
  vi.stubGlobal('location', { href: HREF, assign })
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

const chunk404 = () =>
  new TypeError('Failed to fetch dynamically imported module: https://ci.example.com/assets/Fleet-BK_cL6I_.js')

describe('isChunkLoadError', () => {
  it.each([
    'Failed to fetch dynamically imported module: https://x/assets/Fleet-abc.js',
    'error loading dynamically imported module: https://x/assets/Fleet-abc.js',
    'Importing a module script failed.',
    'Unable to preload CSS for /assets/MbsHowItWorks-0oF-iQfB.css',
    "'text/html' is not a valid JavaScript MIME type.",
  ])('recognises %s', (msg) => {
    expect(isChunkLoadError(new TypeError(msg))).toBe(true)
  })

  it('ignores ordinary errors', () => {
    expect(isChunkLoadError(new TypeError("Cannot read properties of undefined (reading 'repos')"))).toBe(false)
    expect(isChunkLoadError(null)).toBe(false)
  })
})

describe('reloadOnce', () => {
  it('reloads the target once, then refuses inside the window', () => {
    expect(reloadOnce(HREF, 1_000_000)).toBe(true)
    expect(assign).toHaveBeenCalledExactlyOnceWith(HREF)
    expect(reloadOnce(HREF, 1_000_000 + RELOAD_WINDOW_MS - 1)).toBe(false)
    expect(assign).toHaveBeenCalledTimes(1)
  })

  it('allows another reload once the window has passed (a later deploy)', () => {
    expect(reloadOnce(HREF, 1_000_000)).toBe(true)
    expect(reloadOnce(HREF, 1_000_000 + RELOAD_WINDOW_MS)).toBe(true)
    expect(assign).toHaveBeenCalledTimes(2)
  })

  it('never reloads when sessionStorage is unavailable (no guard means it could loop)', () => {
    vi.stubGlobal('sessionStorage', {
      getItem: () => null,
      setItem: () => {
        throw new Error('denied')
      },
    })
    expect(reloadOnce(HREF)).toBe(false)
    expect(assign).not.toHaveBeenCalled()
  })
})

describe('withChunkReload', () => {
  it('passes a loaded module through without reloading', async () => {
    const mod = { FleetPage: () => null }
    await expect(withChunkReload(() => Promise.resolve(mod))()).resolves.toBe(mod)
    expect(assign).not.toHaveBeenCalled()
  })

  it('turns a stale-chunk rejection into one full reload of the page being opened', async () => {
    const load = withChunkReload(() => Promise.reject(chunk404()))
    let settled = false
    void load().then(
      () => (settled = true),
      () => (settled = true),
    )
    await new Promise((r) => setTimeout(r, 0))
    expect(assign).toHaveBeenCalledExactlyOnceWith(HREF)
    // The promise stays pending so the skeleton holds while the browser navigates.
    expect(settled).toBe(false)
  })

  it('rethrows a second failure inside the window so RouteError can offer Reload', async () => {
    const load = withChunkReload(() => Promise.reject(chunk404()))
    void load()
    await new Promise((r) => setTimeout(r, 0))
    await expect(load()).rejects.toThrow(/dynamically imported module/)
    expect(assign).toHaveBeenCalledTimes(1)
  })

  it('treats an empty module (vite:preloadError prevented) like a failed import', async () => {
    const load = withChunkReload(() => Promise.resolve(undefined as unknown as Record<string, unknown>))
    void load()
    await new Promise((r) => setTimeout(r, 0))
    expect(assign).toHaveBeenCalledTimes(1)
    await expect(load()).rejects.toThrow(/empty module/)
  })
})
