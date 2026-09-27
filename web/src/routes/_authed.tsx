import { createRoute, Outlet, redirect } from '@tanstack/react-router'
import { Route as rootRoute } from './__root'
import { useAuthStore } from '@/stores/auth-store'
import { AppShell } from '@/components/layout/AppShell'
import { safeLoginReturn } from '@/lib/login-return'

export const Route = createRoute({
  getParentRoute: () => rootRoute,
  id: '_authed',
  beforeLoad: ({ location }) => {
    const { token, expiresAt } = useAuthStore.getState()
    if (!token || (expiresAt && expiresAt < Date.now())) {
      throw redirect({
        to: '/login',
        search: { redirect: safeLoginReturn(location.href) },
      })
    }
  },
  component: () => (
    <AppShell>
      <Outlet />
    </AppShell>
  ),
})
