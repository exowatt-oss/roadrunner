import { createContext, useContext, type ReactNode } from 'react'

import { useMe } from '@/api/hooks'
import type { User } from '@/api/types'

interface AuthContextValue {
  user: User | null
  /** Where to send a signed-out browser (ROADRUNNER_SIGN_IN_URL), if the console has one. */
  signInUrl: string | null
  isLoading: boolean
  isAuthenticated: boolean
  /** True iff `useMe` failed with something OTHER than a clean 401.
   *  Use to distinguish "backend unreachable / 500" from
   *  "user not signed in". The latter is a normal redirect-to-sign-in
   *  trigger; the former is a real error state a sign-in bounce would not fix. */
  isError: boolean
  error: unknown
  refetch: () => void
}

const AuthContext = createContext<AuthContextValue | undefined>(undefined)

export function AuthProvider({ children }: { children: ReactNode }) {
  const { data, isLoading, isError, error, refetch } = useMe()

  return (
    <AuthContext.Provider
      value={{
        user: data?.user ?? null,
        signInUrl: data?.signInUrl ?? null,
        isLoading,
        isAuthenticated: Boolean(data?.user),
        isError,
        error,
        refetch,
      }}
    >
      {children}
    </AuthContext.Provider>
  )
}

export function useAuth() {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error('useAuth must be used inside <AuthProvider>')
  return ctx
}
