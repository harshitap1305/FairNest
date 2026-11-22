import React, { createContext, useContext, useState, useEffect, useCallback, useRef } from 'react'
import { login as apiLogin, logout as apiLogout, refreshSession, getMe } from '../api/auth'
import { clearPrivateQueries } from './session'
import { setToken } from '../api/client'
import { useQueryClient } from '@tanstack/react-query'

const AuthContext = createContext(null)

export function AuthProvider({ children }) {
  const queryClient = useQueryClient()
  const generation = useRef(0)
  const [user, setUser] = useState(null)
  const [accessToken, setAccessToken] = useState(null)
  const [loading, setLoading] = useState(true)

  const storeToken = useCallback((token) => {
    setToken(token)
    setAccessToken(token)
  }, [])

  const clearSession = useCallback(() => {
    generation.current += 1
    clearPrivateQueries(queryClient)
    setToken(null)
    setAccessToken(null)
    setUser(null)
  }, [queryClient])

  const silentRefresh = useCallback(async () => {
    const started = generation.current
    try {
      const data = await refreshSession()
      const token = data?.access_token
      if (started !== generation.current) return
      if (token) {
        storeToken(token)
        const me = await getMe()
        if (started === generation.current) setUser(me)
      } else {
        clearSession()
      }
    } catch {
      if (started === generation.current) clearSession()
    } finally {
      setLoading(false)
    }
  }, [storeToken, clearSession])

  useEffect(() => {
    silentRefresh()
    const handleForceLogout = () => clearSession()
    window.addEventListener('auth:logout', handleForceLogout)
    return () => window.removeEventListener('auth:logout', handleForceLogout)
  }, [silentRefresh, clearSession])

  const login = useCallback(async (identifier, password) => {
    clearSession()
    const started = generation.current
    const res = await apiLogin(identifier, password)
    const token = res?.access_token
    if (started !== generation.current) return null
    if (token) {
      storeToken(token)
      const me = await getMe()
      if (started !== generation.current) return null
      setUser(me)
      return me
    }
    return res
  }, [storeToken, clearSession])

  const logout = useCallback(async () => {
    try {
      await apiLogout()
    } catch {
      // best-effort
    } finally {
      clearSession()
    }
  }, [clearSession])

  const refreshUser = useCallback(async () => {
    const started = generation.current
    const me = await getMe()
    if (started !== generation.current) return null
    setUser(me)
    return me
  }, [])

  const isAuthenticated = Boolean(accessToken && user)
  const role = user?.role ?? null

  const value = {
    user,
    accessToken,
    isAuthenticated,
    role,
    loading,
    login,
    logout,
    silentRefresh,
    refreshUser,
    setUser,
  }

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

export function useAuth() {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error('useAuth must be used inside <AuthProvider>')
  return ctx
}
