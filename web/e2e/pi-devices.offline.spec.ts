import { expect, test, type Page } from '@playwright/test'

const id = '11111111-1111-4111-8111-111111111111'
const origin = 'http://127.0.0.1:17973'
async function mockHub(page: Page, initial = 'pending') {
  const state = { status: initial, active: true, posts: [] as string[] }
  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url())
    if (url.origin !== origin) return route.abort()
    if (!url.pathname.startsWith('/v1/')) return route.continue()
    let data: unknown = {}
    if (url.pathname === '/v1/auth/admin/login') {
      data = { access_token: 'synthetic-test-only', refresh_token: 'synthetic-refresh', expires_in: 900,
        role: 'admin', agent_id: 'test-admin', permissions: [] }
    } else if (url.pathname.startsWith('/v1/pi-hub/admin/')) {
      if (route.request().method() === 'POST') {
        state.posts.push(url.pathname)
        if (url.pathname.endsWith('/approve')) state.status = 'approved'
        if (url.pathname.endsWith('/deny')) state.status = 'denied'
        if (url.pathname.endsWith('/revoke')) { state.status = 'denied'; state.active = false }
        data = { status: state.status }
      } else if (url.pathname.endsWith('/devices')) {
        data = { devices: [{ device_id: 'device-1', name: 'Laptop', is_active: state.active }] }
      } else {
        data = { request_id: id, name: 'Laptop', origin: 'https://hub.example.test', comparison_code: 'ABC123',
          expires_at: Math.floor(Date.now() / 1000) + 500, status: state.status,
          scopes: ['pi:device'], capabilities: ['snapshot:review'] }
      }
    }
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(data) })
  })
  return state
}
async function login(page: Page) {
  await page.getByLabel('Username').fill('synthetic-admin')
  await page.getByLabel('Password', { exact: true }).fill('synthetic-password')
  await page.getByRole('button', { name: /sign in/i }).click()
}

test('fresh login preserves pairing and keyboard approval is explicit', async ({ page }) => {
  const state = await mockHub(page)
  await page.goto(`/dashboard/pi-devices?pairing=${id}`)
  await expect(page).toHaveURL(/\/dashboard\/login\?/)
  await login(page)
  await expect(page).toHaveURL(new RegExp(`/dashboard/pi-devices\\?pairing=${id}`))
  await expect(page.getByText('ABC123')).toBeVisible()
  await expect(page.getByText('https://hub.example.test')).toBeVisible()
  const approve = page.getByRole('button', { name: 'Approve device' })
  await expect(approve).toBeDisabled()
  expect(state.posts).toEqual([])
  await page.getByRole('checkbox').focus()
  await page.keyboard.press('Space')
  await approve.focus(); await page.keyboard.press('Enter')
  await expect(page.getByText('Approved. Return to Pi to finish connecting before expiry.')).toBeVisible()
  expect(state.posts).toEqual([`/v1/pi-hub/admin/pairings/${id}/approve`])
})

test('denial is explicit and expired requests cannot be approved', async ({ page }) => {
  const state = await mockHub(page)
  await page.goto(`/dashboard/pi-devices?pairing=${id}`); await login(page)
  await page.getByRole('button', { name: 'Deny request' }).click()
  await expect(page.getByText('This request is denied or revoked. No credential can be redeemed.')).toBeVisible()
  state.status = 'expired'
  await page.getByRole('button', { name: 'Refresh status' }).click()
  await expect(page.getByText('This request expired. Start a new connection in Pi.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Approve device' })).toHaveCount(0)
})

test('consumed pairing and lost device can be revoked after confirmation', async ({ page }) => {
  const state = await mockHub(page, 'consumed')
  await page.goto(`/dashboard/pi-devices?pairing=${id}`); await login(page)
  await expect(page.getByText(/credential was delivered once/)).toBeVisible()
  page.once('dialog', (dialog) => dialog.dismiss())
  await page.getByRole('button', { name: 'Revoke pairing' }).click()
  expect(state.posts).toEqual([])
  page.once('dialog', (dialog) => dialog.accept())
  await page.getByRole('button', { name: 'Revoke Laptop' }).click()
  await expect(page.getByText('Laptop — Revoked')).toBeVisible()
  expect(state.posts).toEqual(['/v1/pi-hub/admin/devices/device-1/revoke'])
})

test('login return never navigates to an external URL', async ({ page }) => {
  await mockHub(page)
  await page.goto('/dashboard/login?redirect=%2F%2Fevil.test')
  await login(page)
  await expect(page).toHaveURL(`${origin}/dashboard/agents`)
})
