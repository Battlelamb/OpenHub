import { useState } from 'react'
import { createRoute } from '@tanstack/react-router'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Route as parentRoute } from '../_authed'
import { api } from '@/lib/api-client'
import { Button } from '@/components/ui/button'
import { useAuthStore } from '@/stores/auth-store'

export const Route = createRoute({
  getParentRoute: () => parentRoute,
  path: '/pi-devices',
  validateSearch: (search: Record<string, unknown>) => ({
    pairing: typeof search.pairing === 'string' && /^[a-f0-9-]{36}$/.test(search.pairing) ? search.pairing : undefined,
  }),
  component: function PiDevicesRoute() { return <PiDevicesPage pairingId={Route.useSearch().pairing} /> },
})

interface Pairing {
  request_id: string
  name: string
  origin: string
  comparison_code: string
  status: 'pending' | 'approved' | 'denied' | 'expired' | 'consumed'
  expires_at: number
  scopes: string[]
  capabilities: string[]
}
interface Device { device_id: string; name: string; is_active: boolean }
const base = '/v1/pi-hub/admin'

export function PiDevicesPage({ pairingId }: { pairingId?: string }) {
  const admin = useAuthStore((s) => s.user?.role === 'admin')
  const [compared, setCompared] = useState<string | null>(null)
  const cache = useQueryClient()
  const pairing = useQuery({
    queryKey: ['pi-pairing', pairingId],
    queryFn: () => api<Pairing>(`${base}/pairings/${pairingId}`),
    enabled: admin && Boolean(pairingId),
    refetchInterval: 3000,
  })
  const devices = useQuery({
    queryKey: ['pi-devices'],
    queryFn: () => api<{ devices: Device[] }>(`${base}/devices`),
    enabled: admin,
  })
  const change = useMutation({
    mutationFn: (path: string) => api(path, { method: 'POST' }),
    onSuccess: async () => {
      setCompared(null)
      await Promise.all([
        cache.invalidateQueries({ queryKey: ['pi-pairing'] }),
        cache.invalidateQueries({ queryKey: ['pi-devices'] }),
      ])
    },
  })
  if (!admin) return <p role="alert" className="p-6">An admin login is required to manage Pi devices.</p>
  const p = pairing.data
  // Server time is authoritative; each poll atomically expires old requests.
  const pending = p?.status === 'pending'
  return (
    <main className="space-y-6 p-6 text-zinc-100">
      <h1 className="text-2xl font-semibold">Pi devices</h1>
      <p>Pairing grants snapshot analysis and profile downloads, not remote shell access. Provider credentials stay on each device.</p>
      {change.isError && <p role="alert">Action not confirmed. Refresh and check the current state before retrying.</p>}
      <Button onClick={() => { void devices.refetch(); if (pairingId) void pairing.refetch() }} disabled={change.isPending}>Refresh status</Button>
      {pairingId && (
        <section aria-label="Device approval" className="space-y-4 rounded-lg border border-zinc-700 p-4">
          <h2 className="text-xl font-semibold">Device approval</h2>
          {pairing.isLoading && <p role="status">Loading pairing request...</p>}
          {pairing.isError && <p role="alert">Pairing unavailable. Check the request link or sign in again.</p>}
          {p && <>
            <dl className="space-y-2 break-all">
              <dt>Device name</dt><dd>{p.name}</dd>
              <dt>Hub origin</dt><dd>{p.origin}</dd>
              <dt>Comparison code</dt><dd className="font-mono text-2xl">{p.comparison_code}</dd>
              <dt>Capabilities</dt><dd>{p.capabilities.join(', ')} ({p.scopes.join(', ')})</dd>
              <dt>Expires</dt><dd>{new Date(p.expires_at * 1000).toLocaleString()}</dd>
              <dt>Status</dt><dd role="status">{p.status}</dd>
            </dl>
            {pending && <>
              <p>Approve only if you started this request and the comparison code matches the code shown in Pi.</p>
              <label className="flex items-center gap-3">
                <input type="checkbox" checked={compared === p.request_id} onChange={(e) => setCompared(e.target.checked ? p.request_id : null)} />
                I compared the code in Pi on this device
              </label>
              <div className="flex gap-3">
                <Button disabled={change.isPending || compared !== p.request_id} onClick={() => change.mutate(`${base}/pairings/${p.request_id}/approve`)}>Approve device</Button>
                <Button variant="destructive" disabled={change.isPending} onClick={() => change.mutate(`${base}/pairings/${p.request_id}/deny`)}>Deny request</Button>
              </div>
            </>}
            {p.status === 'approved' && <p>Approved. Return to Pi to finish connecting before expiry.</p>}
            {p.status === 'expired' && <p>This request expired. Start a new connection in Pi.</p>}
            {p.status === 'denied' && <p>This request is denied or revoked. No credential can be redeemed.</p>}
            {p.status === 'consumed' && <p>The credential was delivered once and cannot be shown again. If Pi lost the response, revoke this pairing, then connect again.</p>}
            {(p.status === 'approved' || p.status === 'consumed') && <Button variant="destructive" disabled={change.isPending} onClick={() => {
              if (window.confirm(`Revoke pairing for ${p.name}? Pi will need to connect again.`)) change.mutate(`${base}/pairings/${p.request_id}/revoke`)
            }}>Revoke pairing</Button>}
          </>}
        </section>
      )}
      <section aria-label="Paired devices" className="space-y-3">
        <h2 className="text-xl font-semibold">Paired devices</h2>
        {devices.isLoading && <p role="status">Loading devices...</p>}
        {devices.isError && <p role="alert">Device list unavailable. Try Refresh status.</p>}
        {devices.data?.devices.length === 0 && <p>No paired devices yet. Use /hub connect in Pi.</p>}
        <ul className="space-y-3">{devices.data?.devices.map((d) => (
          <li key={d.device_id} className="flex flex-wrap items-center justify-between gap-3 rounded border border-zinc-700 p-3">
            <span>{d.name} — {d.is_active ? 'Active' : 'Revoked'}<small className="block break-all font-mono">{d.device_id}</small></span>
            {d.is_active && <Button variant="destructive" disabled={change.isPending} onClick={() => {
              if (window.confirm(`Revoke ${d.name}? This disconnects that device from Pi Hub.`)) change.mutate(`${base}/devices/${d.device_id}/revoke`)
            }}>Revoke {d.name}</Button>}
          </li>
        ))}</ul>
      </section>
    </main>
  )
}
