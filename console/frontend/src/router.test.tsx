/**
 * RequireAuth: reauth-loop regression test.
 *
 * On a clean 401 from `/api/auth/me` (an expired proxy session), an old guard called
 * `window.location.reload()`, which just replayed the dead session because the proxy's own
 * cookie was still valid, an infinite reload loop.
 *
 * The correct behaviour bounces ONCE through the operator's sign-in URL (sent in the 401 body
 * as `sign_in_url`) behind a sessionStorage guard, then falls back to a manual sign-in card
 * instead of looping. Without a sign-in URL it never navigates. `isError` never bounces;
 * success clears the guard.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Routes, Route, RouterProvider, createMemoryRouter } from 'react-router-dom'

import { RequireAuth, RouteError } from './router'
import { useAuth } from '@/lib/auth'
import type { User } from '@/api/types'

vi.mock('@/lib/auth', () => ({ useAuth: vi.fn() }))

const mockedUseAuth = vi.mocked(useAuth)

const SSO_RETRY_KEY = 'roadrunner_sign_in_retry'
const SIGN_IN = 'https://auth.example.com/oauth2/start'
const HREF = 'https://example-app.example.com/some/page'
const EXPECTED_SIGN_IN = `${SIGN_IN}?rd=${encodeURIComponent(HREF)}`

const USER: User = {
  email: 'op@example.com',
  name: 'Op',
  picture: null,
}

let replaceSpy: ReturnType<typeof vi.fn>

beforeEach(() => {
  sessionStorage.clear()
  replaceSpy = vi.fn()
  vi.stubGlobal('location', { href: HREF, replace: replaceSpy })
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

function setAuth(value: Partial<ReturnType<typeof useAuth>>) {
  mockedUseAuth.mockReturnValue({
    user: null,
    signInUrl: SIGN_IN,
    isLoading: false,
    isError: false,
    error: null,
    isAuthenticated: false,
    refetch: vi.fn(),
    ...value,
  } as ReturnType<typeof useAuth>)
}

function renderGuard() {
  return render(
    <MemoryRouter initialEntries={['/']}>
      <Routes>
        <Route element={<RequireAuth />}>
          <Route index element={<div>protected content</div>} />
        </Route>
      </Routes>
    </MemoryRouter>,
  )
}

describe('RequireAuth', () => {
  it('bounces once through the sign-in URL on a clean 401 and sets the guard', () => {
    setAuth({ user: null, isLoading: false, isError: false })
    renderGuard()

    expect(replaceSpy).toHaveBeenCalledTimes(1)
    expect(replaceSpy).toHaveBeenCalledWith(EXPECTED_SIGN_IN)
    expect(sessionStorage.getItem(SSO_RETRY_KEY)).toBe('1')
    // Never the old reload-loop behaviour.
    expect(screen.queryByText('protected content')).not.toBeInTheDocument()
  })

  it('does not bounce again once the guard is set, shows a manual sign-in card', () => {
    sessionStorage.setItem(SSO_RETRY_KEY, '1')
    setAuth({ user: null, isLoading: false, isError: false })
    renderGuard()

    expect(replaceSpy).not.toHaveBeenCalled()
    expect(screen.getByText('Sign-in required')).toBeInTheDocument()
    const link = screen.getByRole('link', { name: /^sign in$/i })
    expect(link).toHaveAttribute('href', EXPECTED_SIGN_IN)
  })

  it('never navigates without a sign-in URL', () => {
    setAuth({ user: null, signInUrl: null })
    renderGuard()

    expect(replaceSpy).not.toHaveBeenCalled()
    expect(screen.getByText('Sign-in required')).toBeInTheDocument()
    expect(screen.queryByRole('link')).not.toBeInTheDocument()
  })

  it('never bounces through the sign-in page on a non-401 backend error', () => {
    setAuth({ user: null, isLoading: false, isError: true, error: new Error('boom') })
    renderGuard()

    expect(replaceSpy).not.toHaveBeenCalled()
    expect(screen.getByText(/couldn't load your session/i)).toBeInTheDocument()
  })

  it('renders protected content and clears the guard once authenticated', () => {
    sessionStorage.setItem(SSO_RETRY_KEY, '1')
    setAuth({ user: USER, isLoading: false, isError: false, isAuthenticated: true })
    renderGuard()

    expect(replaceSpy).not.toHaveBeenCalled()
    expect(screen.getByText('protected content')).toBeInTheDocument()
    expect(sessionStorage.getItem(SSO_RETRY_KEY)).toBeNull()
  })
})

describe('RouteError', () => {
  function renderThrowing(err: Error) {
    function Boom(): never {
      throw err
    }
    const router = createMemoryRouter([{ path: '/', element: <Boom />, errorElement: <RouteError /> }])
    return render(<RouterProvider router={router} />)
  }

  it('tells a stale tab to reload when a page chunk is gone', () => {
    const reload = vi.fn()
    vi.stubGlobal('location', { href: HREF, replace: replaceSpy, reload })
    vi.spyOn(console, 'error').mockImplementation(() => {})
    renderThrowing(new TypeError('Failed to fetch dynamically imported module: https://x/assets/Fleet-old.js'))
    expect(screen.getByText('The console was updated')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Reload' }))
    expect(reload).toHaveBeenCalledTimes(1)
  })

  it('offers Reload for any other render error too', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    renderThrowing(new Error('kaboom'))
    expect(screen.getByText('Something went wrong')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Reload' })).toBeInTheDocument()
  })
})
