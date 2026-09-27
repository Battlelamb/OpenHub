import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { api } from '@/lib/api-client'
import { useAuthStore } from '@/stores/auth-store'
import { PiDevicesPage } from './pi-devices'

vi.mock('@/lib/api-client', () => ({ api: vi.fn() }))
const id = '11111111-1111-4111-8111-111111111111'
const base = '/v1/pi-hub/admin'
let status = 'pending'
let active = true
let cache: QueryClient
const calls = vi.mocked(api)
function show() {
  cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  return render(<QueryClientProvider client={cache}><PiDevicesPage pairingId={id} /></QueryClientProvider>)
}
beforeEach(() => {
  status = 'pending'; active = true; calls.mockReset()
  useAuthStore.getState().setSession('synthetic', 'synthetic-refresh', 900, { id: 'admin', name: 'admin', role: 'admin' })
  calls.mockImplementation(async (path, options) => {
    if (options?.method === 'POST') {
      if (path.endsWith('/approve')) status = 'approved'
      if (path.endsWith('/deny')) status = 'denied'
      if (path.endsWith('/revoke')) { status = 'denied'; active = false }
      return { status } as any
    }
    if (path.endsWith('/devices')) return { devices: [{ device_id: 'device-1', name: 'Laptop', is_active: active }] } as any
    return { request_id: id, name: 'Laptop', origin: 'https://hub.example.test', comparison_code: 'ABC123', status,
      expires_at: Math.floor(Date.now() / 1000) + 500, scopes: ['pi:device'], capabilities: ['snapshot:review'] } as any
  })
})
afterEach(() => { cleanup(); cache?.clear(); vi.restoreAllMocks(); useAuthStore.getState().clear() })

describe('Pi browser device approval', () => {
  it('shows identity/origin/code and requires a separate explicit approval', async () => {
    const user = userEvent.setup(); show()
    expect(await screen.findByText('ABC123')).toBeVisible()
    expect(screen.getByText('https://hub.example.test')).toBeVisible()
    expect(screen.getByText(/snapshot:review/)).toBeVisible()
    const approve = screen.getByRole('button', { name: 'Approve device' })
    expect(approve).toBeDisabled()
    expect(calls.mock.calls.every(([, opts]) => opts?.method !== 'POST')).toBe(true)
    await user.click(screen.getByRole('checkbox'))
    await user.click(approve)
    await screen.findByText('Approved. Return to Pi to finish connecting before expiry.')
    expect(calls).toHaveBeenCalledWith(`${base}/pairings/${id}/approve`, { method: 'POST' })
  })
  it('can deny without approving and expired requests cannot be approved', async () => {
    const user = userEvent.setup(); show()
    await user.click(await screen.findByRole('button', { name: 'Deny request' }))
    await screen.findByText('This request is denied or revoked. No credential can be redeemed.')
    expect(calls).toHaveBeenCalledWith(`${base}/pairings/${id}/deny`, { method: 'POST' })
    status = 'expired'; await user.click(screen.getByRole('button', { name: 'Refresh status' }))
    await screen.findByText('This request expired. Start a new connection in Pi.')
    expect(screen.queryByRole('button', { name: 'Approve device' })).not.toBeInTheDocument()
  })
  it('supports lost-response recovery, but not without revocation confirmation', async () => {
    status = 'consumed'
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const user = userEvent.setup(); show()
    const button = await screen.findByRole('button', { name: 'Revoke pairing' })
    expect(screen.getByText(/credential was delivered once/)).toBeVisible()
    await user.click(button)
    expect(calls.mock.calls.every(([, opts]) => opts?.method !== 'POST')).toBe(true)
    confirm.mockReturnValue(true); await user.click(button)
    await waitFor(() => expect(calls).toHaveBeenCalledWith(`${base}/pairings/${id}/revoke`, { method: 'POST' }))
  })
  it('revokes a lost device through the admin API and never displays a credential', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const user = userEvent.setup(); show()
    await user.click(await screen.findByRole('button', { name: 'Revoke Laptop' }))
    await screen.findByText(/Laptop — Revoked/)
    expect(calls).toHaveBeenCalledWith(`${base}/devices/device-1/revoke`, { method: 'POST' })
    expect(screen.queryByText('synthetic-refresh')).not.toBeInTheDocument()
  })
  it('fails closed for a non-admin without requests', async () => {
    useAuthStore.getState().clear(); show()
    expect(screen.getByRole('alert')).toHaveTextContent('An admin login is required')
    expect(calls).not.toHaveBeenCalled()
  })
})
