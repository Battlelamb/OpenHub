import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { PiTaskReview } from './PiTaskReview'
import { api } from '@/lib/api-client'
import { useAuthStore } from '@/stores/auth-store'

const mutate = vi.hoisted(() => vi.fn())
vi.mock('@/lib/api-client', () => ({ api: vi.fn(async () => ({ status: 'waiting_approval', model: 'vendor/model:free',
  goal: 'Review only', snapshot: '<script>not executed</script>', snapshot_sha256: 'hash', sender: 'a', target: 'b',
  profile_revision: 'revision', review_sha256: 'task-result-proof', result: { text: '<b>Untrusted text</b>' } })) }))
vi.mock('@/hooks/queries/useTasks', () => ({ useTransitionTaskStatus: () => ({ mutate, isPending: false, isError: false }) }))
let cache: QueryClient
function show() { cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(<QueryClientProvider client={cache}><PiTaskReview taskId="task" /></QueryClientProvider>) }
beforeEach(() => { mutate.mockClear(); vi.mocked(api).mockClear(); useAuthStore.getState().setSession('synthetic', 'synthetic', 900, { id: 'admin', name: 'admin', role: 'admin' }) })
afterEach(() => { cleanup(); cache?.clear(); vi.restoreAllMocks(); useAuthStore.getState().clear() })
describe('private Pi result review', () => {
  it('renders inert text and requires explicit human confirmation', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    show(); await screen.findByText('<b>Untrusted text</b>')
    expect(document.querySelector('script')).toBeNull()
    expect(mutate).not.toHaveBeenCalled()
    const user = userEvent.setup(); await user.click(screen.getByRole('button', { name: 'Approve reviewed result' }))
    expect(mutate).not.toHaveBeenCalled()
    confirm.mockReturnValue(true); await user.click(screen.getByRole('button', { name: 'Approve reviewed result' }))
    expect(api).toHaveBeenCalledWith('/v1/pi-hub/admin/tasks/task/approve', {
      method: 'POST', body: JSON.stringify({ review_sha256: 'task-result-proof' }),
    })
    expect(mutate).not.toHaveBeenCalled()
  })
  it('requires confirmation before cancelling uncertain work without retry', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    show(); await screen.findByText('<b>Untrusted text</b>')
    const user = userEvent.setup(); await user.click(screen.getByRole('button', { name: 'Cancel Pi task' }))
    expect(mutate).not.toHaveBeenCalled()
    confirm.mockReturnValue(true); await user.click(screen.getByRole('button', { name: 'Cancel Pi task' }))
    expect(mutate).toHaveBeenCalledWith({ taskId: 'task', status: 'cancelled' }, expect.any(Object))
  })
  it('offers no approval when fetching the private review fails', async () => {
    vi.mocked(api).mockRejectedValueOnce(new Error('unavailable'))
    show()
    await screen.findByRole('alert')
    expect(screen.queryByRole('button', { name: 'Approve reviewed result' })).toBeNull()
    expect(mutate).not.toHaveBeenCalled()
  })
  it('never falls back to generic PATCH after a stale-review conflict', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    show(); await screen.findByText('<b>Untrusted text</b>')
    vi.mocked(api).mockRejectedValueOnce(new Error('review changed'))
    await userEvent.click(screen.getByRole('button', { name: 'Approve reviewed result' }))
    await screen.findByRole('alert')
    expect(mutate).not.toHaveBeenCalled()
    expect(screen.getByText('<b>Untrusted text</b>')).toBeVisible()
  })
  it('does not request private content for a non-admin', () => {
    useAuthStore.getState().clear(); show()
    expect(screen.getByText(/private to participants/)).toBeVisible()
    expect(api).not.toHaveBeenCalled()
  })
})
