import axios from 'axios'

// ─── Token store (in-memory only) ───────────────────────────────────────────
let _accessToken = null
let _sessionVersion = 0

export function setToken(token) {
  if (token === null) _sessionVersion += 1
  _accessToken = token
}

export function getToken() {
  return _accessToken
}

export function generateIdempotencyKey() {
  return crypto.randomUUID()
}

// ─── Axios instance ──────────────────────────────────────────────────────────
const client = axios.create({
  baseURL: '/api/v1',
  withCredentials: true, // send httpOnly refresh cookie
  headers: {
    'Content-Type': 'application/json',
    'X-Requested-With': 'XMLHttpRequest',
  },
})

// Request interceptor: attach access token & handle FormData multipart headers
client.interceptors.request.use(
  (config) => {
    const token = getToken()
    if (token) {
      config.headers.Authorization = `Bearer ${token}`
    }
    if (config.data instanceof FormData) {
      delete config.headers['Content-Type']
    }
    return config
  },
  (error) => Promise.reject(error)
)

// Track whether a refresh is in-flight to avoid multiple concurrent refreshes
let _refreshPromise = null

export function refreshAccessToken() {
  if (!_refreshPromise) {
    const started = _sessionVersion
    _refreshPromise = client.post('/auth/refresh').then((res) => {
      if (started !== _sessionVersion) {
        const error = new Error('Session changed during refresh')
        error.sessionChanged = true
        throw error
      }
      const token = res.data?.access_token
      if (token) setToken(token)
      return token
    }).finally(() => { _refreshPromise = null })
  }
  return _refreshPromise
}

// Response interceptor: silent refresh on 401
client.interceptors.response.use(
  (response) => response,
  async (error) => {
    const originalRequest = error.config

    if (
      error.response?.status === 401 &&
      !originalRequest?._retried &&
      !originalRequest?.url?.includes('/auth/refresh') &&
      !originalRequest?.url?.includes('/auth/login')
    ) {
      originalRequest._retried = true

      try {
        const newToken = await refreshAccessToken()
        if (newToken) {
          originalRequest.headers.Authorization = `Bearer ${newToken}`
          return client(originalRequest)
        }
      } catch (_refreshError) {
        if (_refreshError.sessionChanged) return Promise.reject(_refreshError)
        setToken(null)
        window.dispatchEvent(new CustomEvent('auth:logout'))
        return Promise.reject(_refreshError)
      }
    }

    return Promise.reject(error)
  }
)

export default client
