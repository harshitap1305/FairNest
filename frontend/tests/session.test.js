import test from 'node:test'
import assert from 'node:assert/strict'
import { QueryClient } from '@tanstack/react-query'
import { clearPrivateQueries } from '../src/auth/session.js'
import client, { getToken, setToken, refreshAccessToken } from '../src/api/client.js'

test('logout removes private data and prevents an old in-flight query repopulating it', async () => {
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  queries.setQueryData(['my-credits'], { credits: 9, user: 'previous' })
  let finish
  const pending = queries.fetchQuery({ queryKey: ['sessions'], queryFn: () => new Promise((resolve) => { finish = resolve }) })
  const rejected = assert.rejects(pending)
  clearPrivateQueries(queries)
  finish([{ user: 'previous' }])
  await rejected
  assert.equal(queries.getQueryData(['my-credits']), undefined)
  assert.equal(queries.getQueryData(['sessions']), undefined)
  assert.equal(queries.getQueryCache().getAll().length, 0)
})

test('bootstrap and concurrent callers share one refresh request', async () => {
  let calls = 0
  client.defaults.adapter = async (config) => {
    calls += 1
    return { data: { access_token: 'fresh' }, status: 200, headers: {}, config }
  }
  const result = await Promise.all([refreshAccessToken(), refreshAccessToken(), refreshAccessToken()])
  assert.deepEqual(result, ['fresh', 'fresh', 'fresh'])
  assert.equal(calls, 1)
})

test('a refresh started before logout cannot restore the old account token', async () => {
  let finish
  client.defaults.adapter = (config) => new Promise((resolve) => { finish = () => resolve({ data: { access_token: 'old' }, status: 200, headers: {}, config }) })
  const pending = refreshAccessToken()
  await new Promise((resolve) => setImmediate(resolve))
  setToken(null)
  finish()
  await assert.rejects(pending, /Session changed/)
  assert.equal(getToken(), null)
})
