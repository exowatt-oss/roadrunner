import { afterEach, describe, expect, it, vi } from 'vitest'

import { ApiError, READ_TIMEOUT_MS, fetchApi } from './client'

afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

/** A fetch that never answers until its signal aborts, a starved backend. */
function hangingFetch() {
  return vi.fn(
    (_url: string, init: RequestInit) =>
      new Promise<Response>((_res, rej) => {
        init.signal?.addEventListener('abort', () => rej(init.signal?.reason))
      }),
  )
}

describe('fetchApi', () => {
  it('fails a hung read after READ_TIMEOUT_MS instead of waiting forever', async () => {
    vi.useFakeTimers()
    vi.stubGlobal('fetch', hangingFetch())
    const p = fetchApi('/analytics/fleet?days=7')
    const check = expect(p).rejects.toMatchObject({ name: 'ApiError', status: 0, message: 'Request timed out after 30 s' })
    await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS)
    await check
  })

  it('still honours a caller abort', async () => {
    vi.stubGlobal('fetch', hangingFetch())
    const ctrl = new AbortController()
    const p = fetchApi('/now', { signal: ctrl.signal })
    ctrl.abort(new DOMException('gone', 'AbortError'))
    await expect(p).rejects.toMatchObject({ name: 'AbortError' })
  })

  it('does not dump an HTML error page into the message', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve(new Response('<html><body>502 Bad Gateway</body></html>', { status: 502, headers: { 'content-type': 'text/html' } })),
      ),
    )
    const err = await fetchApi('/now').catch((e: unknown) => e)
    expect(err).toBeInstanceOf(ApiError)
    expect((err as ApiError).message).toBe('HTTP 502')
  })

  it('returns JSON on success', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() => Promise.resolve(new Response('{"ok":true}', { status: 200, headers: { 'content-type': 'application/json' } }))),
    )
    await expect(fetchApi('/now')).resolves.toEqual({ ok: true })
  })
})
