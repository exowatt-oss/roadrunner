// Centralised env access. Vite exposes only `VITE_`-prefixed vars.
const apiBase = (import.meta.env.VITE_API_BASE_URL ?? '/api').replace(/\/$/, '')

export class ApiError extends Error {
  status: number
  body: unknown

  constructor(status: number, body: unknown) {
    let message = 'API error'
    if (typeof body === 'string')
      // An HTML error page (the edge's 502 during a deploy) is not a message.
      message = /^\s*</.test(body) ? `HTTP ${status}` : body.slice(0, 300)
    else if (body && typeof body === 'object' && 'detail' in body) {
      const detail = (body as { detail?: unknown }).detail
      if (typeof detail === 'string') message = detail
      else if (detail && typeof detail === 'object' && 'message' in detail)
        message = String((detail as { message?: unknown }).message)
      else if (Array.isArray(detail)) message = detail.map((d) => String(d)).join('; ')
    }
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.body = body
  }
}

type FetchOptions = Omit<RequestInit, 'body'> & { body?: unknown; timeoutMs?: number }

/**
 * Client-side bound on one request. Without it a request stuck behind a starved backend or the
 * edge keeps its page on a skeleton forever; with it the query fails, react-query retries once,
 * and the page shows an error with Retry. Reads are quick (p95 well under a second, the slowest
 * cold read is ~10 s), so 30 s is a failure, not a slow answer. Writes get longer.
 */
export const READ_TIMEOUT_MS = 30_000
export const WRITE_TIMEOUT_MS = 120_000

function withTimeout(signal: AbortSignal | null | undefined, ms: number): { signal: AbortSignal; done: () => void } {
  const ctrl = new AbortController()
  const timer = setTimeout(() => ctrl.abort(new DOMException(`Request timed out after ${ms / 1000} s`, 'TimeoutError')), ms)
  const onAbort = () => ctrl.abort(signal?.reason)
  if (signal) {
    if (signal.aborted) ctrl.abort(signal.reason)
    else signal.addEventListener('abort', onAbort, { once: true })
  }
  return {
    signal: ctrl.signal,
    done: () => {
      clearTimeout(timer)
      signal?.removeEventListener('abort', onAbort)
    },
  }
}

/**
 * Fetch wrapper that:
 *   - prepends VITE_API_BASE_URL (defaults to `/api`)
 *   - sends cookies (`credentials: include`) so session cookies stick
 *   - JSON-encodes the request body unless it's already FormData / Blob
 *   - parses JSON or text on response
 *   - throws ApiError on non-2xx
 */
export async function fetchApi<T = unknown>(
  path: string,
  options: FetchOptions = {},
): Promise<T> {
  const { body, headers, timeoutMs, signal, ...rest } = options
  const method = (rest.method ?? 'GET').toUpperCase()
  const bound = withTimeout(
    signal,
    timeoutMs ?? (method === 'GET' || method === 'HEAD' ? READ_TIMEOUT_MS : WRITE_TIMEOUT_MS),
  )

  const isFormData = body instanceof FormData
  const isBlob = body instanceof Blob

  const finalHeaders: Record<string, string> = {
    Accept: 'application/json',
    ...((headers as Record<string, string> | undefined) ?? {}),
  }
  if (!isFormData && !isBlob && body !== undefined) {
    finalHeaders['Content-Type'] = 'application/json'
  }

  const finalBody: BodyInit | undefined =
    body === undefined
      ? undefined
      : isFormData || isBlob
        ? (body as BodyInit)
        : JSON.stringify(body)

  try {
    const res = await fetch(`${apiBase}${path}`, {
      credentials: 'include',
      headers: finalHeaders,
      body: finalBody,
      ...rest,
      signal: bound.signal,
    })

    if (res.status === 204) return undefined as T

    const contentType = res.headers.get('content-type') ?? ''
    const payload: unknown = contentType.includes('application/json')
      ? await res.json().catch(() => undefined)
      : await res.text()

    if (!res.ok) throw new ApiError(res.status, payload)

    return payload as T
  } catch (err) {
    const reason = bound.signal.reason as unknown
    if (bound.signal.aborted && reason instanceof DOMException && reason.name === 'TimeoutError') {
      throw new ApiError(0, reason.message)
    }
    throw err
  } finally {
    bound.done()
  }
}
