import { test as base, expect } from '@playwright/test'
import AxeBuilder from '@axe-core/playwright'
import { execFileSync } from 'node:child_process'

const test = base.extend({
  scenario: async ({ request }, use) => {
    const users = JSON.parse(execFileSync(process.env.FAIRNEST_TEST_PYTHON || 'python', ['../backend/scripts/browser_server.py', '--seed'], { encoding: 'utf8', env: process.env }))
    const headers = { Authorization: `Bearer ${users.admin_token}` }
    const api = async (method, path, data) => {
      const response = await request[method](`http://127.0.0.1:5174/api/v1${path}`, { headers, data })
      expect(response.ok(), await response.text()).toBeTruthy()
      return response.json()
    }
    const hostel = await api('post', '/admin/hostels', { name: 'Browser Hostel A', code: 'BROWSER-A', allowed_gender: 'M', allowed_years: [1] })
    const foreign = await api('post', '/admin/hostels', { name: 'Private Hostel B', code: 'BROWSER-B', allowed_gender: 'M', allowed_years: [1] })
    for (const [place, rooms] of [[hostel, '101:2,102:2,103:1'], [foreign, '901:1']]) {
      const floor = await api('post', `/admin/hostels/${place._id}/floors`, { floor_no: 1, label: 'Floor 1' })
      await api('post', `/admin/floors/${floor._id}/rooms/from-list`, { room_numbers: rooms, capacity: 2 })
    }
    for (const name of ['leader', 'member', 'invited', 'outsider', 'warden']) {
      await api('put', `/admin/users/${users[name].id}/hostels`, name === 'warden' ? { managed_hostel_ids: [hostel._id] } : { hostel_ids: [name === 'outsider' ? foreign._id : hostel._id] })
    }
    const cycle = await api('post', '/admin/cycles', { name: 'Browser Release A', hostel_id: hostel._id, freeze_hours: 48 })
    await api('post', `/admin/cycles/${cycle._id}/open`, {})
    const other = await api('post', '/admin/cycles', { name: 'Private Release B', hostel_id: foreign._id, freeze_hours: 48 })
    await api('post', `/admin/cycles/${other._id}/open`, {})
    await use({ users, cycle, other, api })
  },
})

async function login(page, user, password) {
  await page.goto('/login')
  await page.getByLabel('Email or Roll Number').fill(user.email)
  await page.getByLabel('Password', { exact: true }).fill(password)
  const response = page.waitForResponse(r => r.url().endsWith('/api/v1/auth/login') && r.request().method() === 'POST')
  await page.getByRole('button', { name: 'Sign In', exact: true }).click()
  const body = await (await response).json()
  await expect(page).not.toHaveURL(/\/login$/)
  return body.access_token
}

async function accessible(page) {
  const result = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy()
  expect(result.violations.map(v => ({ id: v.id, nodes: v.nodes.map(n => ({ target: n.target, html: n.html, summary: n.failureSummary })) }))).toEqual([])
}

async function pair(page, browser, scenario) {
  const { users } = scenario
  await login(page, users.leader, users.password)
  await page.goto('/student/group')
  await page.getByRole('button', { name: 'Create a Group', exact: true }).click()
  await page.getByLabel('Group name (optional)').fill('Browser Friends')
  await page.getByRole('button', { name: 'Create', exact: true }).click()
  await page.getByLabel('Student roll number or email').fill(users.member.roll)
  await page.getByRole('button', { name: 'Send Invite', exact: true }).click()
  await expect(page.getByText('INVITED', { exact: true })).toBeVisible()
  const context = await browser.newContext()
  const member = await context.newPage()
  await login(member, users.member, users.password)
  await member.goto('/student/group')
  await member.getByRole('button', { name: 'Accept', exact: true }).click()
  await expect(member.getByText('Browser Friends', { exact: true })).toBeVisible()
  await page.goto('/student/preferences')
  await expect(page.getByRole('button', { name: /Room 101, capacity 2/ })).toBeEnabled()
  return { context, member }
}

async function submit(page) {
  for (const room of ['101', '102']) await page.getByRole('button', { name: new RegExp(`Room ${room}, capacity 2`) }).click()
  await page.getByRole('button', { name: 'Submit Application', exact: true }).click()
  await expect(page.getByText('SUBMITTED', { exact: true })).toBeVisible()
}

async function allocate(scenario) {
  await scenario.api('post', `/admin/cycles/${scenario.cycle._id}/close-window`, {})
  const result = await scenario.api('post', `/admin/cycles/${scenario.cycle._id}/allocate`, {})
  expect(result.allotted).toBe(1)
}

async function acceptBoth(page, member) {
  await page.goto('/student/allotment')
  await page.getByRole('button', { name: 'Accept Room', exact: true }).click()
  await expect(page.getByText(/Waiting for all remaining group members/)).toBeVisible()
  await member.goto('/student/allotment')
  await member.getByRole('button', { name: 'Accept Room', exact: true }).click()
  await expect(member.getByText('Allotment Confirmed', { exact: true })).toBeVisible()
  await page.reload()
  await expect(page.getByText('Allotment Confirmed', { exact: true })).toBeVisible()
}

test('activation and login use real tokens and accessible forms', async ({ page, scenario }) => {
  await page.goto(`/activate?token=${scenario.users.activation_token}`)
  await accessible(page)
  await page.getByLabel('Create Password', { exact: true }).fill(scenario.users.password)
  await page.getByLabel('Confirm Password', { exact: true }).fill(scenario.users.password)
  await page.getByRole('button', { name: 'Activate Account', exact: true }).click()
  await expect(page.getByText('Account Activated!', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Go to Login', exact: true }).click()
  await accessible(page)
  await login(page, scenario.users.invited, scenario.users.password)
  await expect(page.getByRole('main')).toBeVisible()
  await accessible(page)
})

test('group invitations and preference submission persist through the API', async ({ page, browser, scenario }) => {
  const { context, member } = await pair(page, browser, scenario)
  try {
    await accessible(member)
    await submit(page)
    await accessible(page)
    await page.reload()
    await expect(page.getByText('SUBMITTED', { exact: true })).toBeVisible()
  } finally { await context.close() }
})

test('unanimous member acceptance confirms the same room for both students', async ({ page, browser, scenario }) => {
  const { context, member } = await pair(page, browser, scenario)
  try {
    await submit(page)
    await allocate(scenario)
    await acceptBoth(page, member)
    await accessible(page)
  } finally { await context.close() }
})

test('maintenance recovery revokes and blocks the unsafe room and offers the next choice', async ({ page, browser, scenario }) => {
  const { context, member } = await pair(page, browser, scenario)
  try {
    await submit(page)
    await allocate(scenario)
    await acceptBoth(page, member)
    await login(page, scenario.users.warden, scenario.users.password)
    await page.goto('/warden/allotments')
    await page.getByLabel('Status').click()
    await page.getByRole('option', { name: 'CONFIRMED', exact: true }).click()
    await page.getByRole('button', { name: 'Revoke and block room', exact: true }).click()
    await page.getByLabel('Audit Reason (minimum 10 characters)').fill('Unsafe wiring found during browser recovery drill')
    await accessible(page)
    await page.getByRole('dialog').getByRole('button', { name: 'Revoke and Block Room', exact: true }).click()
    await expect(page.getByRole('dialog')).not.toBeVisible()
    const rooms = await scenario.api('get', `/cycles/${scenario.cycle._id}/rooms`)
    expect(rooms.find(r => r.room_no === '101').status).toBe('BLOCKED')
    expect(rooms.find(r => r.room_no === '102').status).toBe('HELD')
    await member.goto('/student/allotment')
    await expect(member.getByRole('button', { name: 'Accept Room', exact: true })).toBeEnabled()
    await expect(member.getByText(/Room 102/)).toBeVisible()
  } finally { await context.close() }
})

test('hostel isolation hides foreign releases and rejects direct resource requests', async ({ page, scenario }) => {
  const token = await login(page, scenario.users.outsider, scenario.users.password)
  await page.goto('/student/group')
  await expect(page.getByText(/Private Release B/).first()).toBeVisible()
  await expect(page.getByText(/Browser Release A/)).toHaveCount(0)
  const foreign = await page.request.get(`/api/v1/cycles/${scenario.cycle._id}/rooms`, { headers: { Authorization: `Bearer ${token}` } })
  expect(foreign.status()).toBe(404)
  await accessible(page)
})

test('keyboard ranking, navigation and mobile layout remain usable', async ({ page, browser, scenario }) => {
  const { context } = await pair(page, browser, scenario)
  try {
    const first = page.getByRole('button', { name: /Room 101, capacity 2/ })
    await first.focus()
    await page.keyboard.press('Enter')
    await expect(first).toHaveAttribute('aria-pressed', 'true')
    await page.keyboard.press('Tab')
    await expect(page.getByRole('button', { name: /Room 102, capacity 2/ })).toBeFocused()
    await page.keyboard.press('Space')
    const move = page.getByRole('button', { name: 'Move Room 102 up', exact: true })
    await move.focus()
    await page.keyboard.press('Enter')
    await expect(page.getByRole('button', { name: 'Move Room 102 up', exact: true })).toBeDisabled()
    await accessible(page)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy()
    const menu = page.getByRole('button', { name: 'Open navigation', exact: true })
    if (await menu.isVisible()) {
      await menu.focus()
      await page.keyboard.press('Enter')
      await expect(page.getByRole('navigation', { name: 'Main navigation' })).toBeVisible()
      await page.keyboard.press('Escape')
      await expect(page.getByRole('navigation', { name: 'Main navigation' })).not.toBeVisible()
      await expect(menu).toBeFocused()
    }
  } finally { await context.close() }
})
