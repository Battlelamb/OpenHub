import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { render, screen, waitFor, cleanup } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import '@/i18n'
import { LoginForm } from './LoginForm'
import { safeLoginReturn } from '@/lib/login-return'
import { useAuthStore } from '@/stores/auth-store'

vi.mock('@/lib/api-client', () => ({ api: vi.fn(async () => ({ access_token: 'synthetic', refresh_token: 'synthetic-refresh',
  expires_in: 900, role: 'admin', agent_id: null, permissions: [] })) }))
beforeEach(() => { vi.spyOn(window, 'scrollTo').mockImplementation(() => {}) })
afterEach(() => { cleanup(); useAuthStore.getState().clear(); vi.restoreAllMocks() })

describe('login return integration', () => {
  it.each(['/pi-devices?pairing=11111111-1111-4111-8111-111111111111', '//evil.test'])('returns safely after login from %s', async (requested) => {
    const root = createRootRoute({ component: Outlet })
    const login = createRoute({ getParentRoute: () => root, path: '/login', component: LoginForm,
      validateSearch: (s: Record<string, unknown>) => ({ redirect: safeLoginReturn(s.redirect) }) })
    const target = createRoute({ getParentRoute: () => root, path: '/pi-devices', component: () => <p>Device approvals ready</p>,
      validateSearch: (s: Record<string, unknown>) => ({ pairing: s.pairing }) })
    const agents = createRoute({ getParentRoute: () => root, path: '/agents', component: () => <p>Safe default ready</p> })
    const router = createRouter({ routeTree: root.addChildren([login, target, agents]), basepath: '/dashboard',
      history: createMemoryHistory({ initialEntries: [`/dashboard/login?redirect=${encodeURIComponent(requested)}`] }) })
    render(<RouterProvider router={router} />)
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Username'), 'test-admin')
    await user.type(screen.getByLabelText('Password'), 'synthetic-test-password')
    await user.click(screen.getByRole('button', { name: /sign in/i }))
    if (requested.startsWith('/pi-devices')) {
      await screen.findByText('Device approvals ready')
      expect(router.state.location.search).toMatchObject({ pairing: '11111111-1111-4111-8111-111111111111' })
    } else await screen.findByText('Safe default ready')
    await waitFor(() => expect(router.state.location.pathname).not.toContain('evil'))
  })
})
