import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '@/lib/api-client'
import { useAuthStore } from '@/stores/auth-store'
import { useTransitionTaskStatus } from '@/hooks/queries/useTasks'
import { Button } from '@/components/ui/button'
import { qk } from '@/lib/query-keys'

interface PiTask {
  status: string; goal: string; snapshot: string; snapshot_sha256: string
  sender: string; target: string; model: string; profile_revision: string
  result: { text: string } | null; review_sha256: string | null
}

/** Private text is fetched separately, only for the authenticated human admin. */
export function PiTaskReview({ taskId }: { taskId: string }) {
  const admin = useAuthStore((s) => s.user?.role === 'admin')
  const task = useQuery({ queryKey: ['pi-task', taskId], enabled: admin,
    queryFn: () => api<PiTask>(`/v1/pi-hub/tasks/${taskId}`), refetchInterval: 5000 })
  const transition = useTransitionTaskStatus()
  const cache = useQueryClient()
  const approve = useMutation({
    mutationFn: (review: string) => api(`/v1/pi-hub/admin/tasks/${taskId}/approve`, {
      method: 'POST', body: JSON.stringify({ review_sha256: review }),
    }),
    onSuccess: () => {
      void task.refetch()
      void cache.invalidateQueries({ queryKey: qk.tasks.all })
    },
  })
  const pending = transition.isPending || approve.isPending
  if (!admin) return <p>Pi snapshot and result are private to participants and admins.</p>
  return <section aria-label="Private Pi review" className="mb-4 space-y-3 rounded border border-zinc-700 p-4">
    <h2 className="text-lg font-semibold">Private Pi review</h2>
    {task.isLoading && <p role="status">Loading private review...</p>}
    {(task.isError || transition.isError || approve.isError) && <p role="alert">Private review or approval unavailable. Refresh before retrying.</p>}
    {task.data && <>
      <p>{task.data.status} — {task.data.model}</p>
      <p>Goal: {task.data.goal}</p>
      <p className="break-all text-xs">Sender: {task.data.sender} | Target: {task.data.target} | Revision: {task.data.profile_revision}</p>
      <details><summary>Shared snapshot ({task.data.snapshot_sha256})</summary><pre className="whitespace-pre-wrap break-words">{task.data.snapshot}</pre></details>
      <pre className="whitespace-pre-wrap break-words">{task.data.result?.text ?? 'No result recorded yet. Closed Pi executes no new work.'}</pre>
      {['queued', 'claimed', 'running', 'waiting_approval'].includes(task.data.status) && <Button variant="destructive" disabled={pending} onClick={() => {
        if (window.confirm('Cancel this Pi task without rerunning it? Its snapshot and evidence will be retained.')) {
          transition.mutate({ taskId, status: 'cancelled' }, { onSuccess: () => { void task.refetch() } })
        }
      }}>Cancel Pi task</Button>}
      {!task.isError && task.data.status === 'waiting_approval' && task.data.result && task.data.review_sha256 && <>
        <p>This is untrusted model output, not verified completion. Do not execute it.</p>
        <Button disabled={pending} onClick={() => {
          const proof = task.data.review_sha256
          if (proof && window.confirm('Have you reviewed this result and explicitly approve it?')) {
            approve.mutate(proof)
          }
        }}>Approve reviewed result</Button>
      </>}
    </>}
  </section>
}
