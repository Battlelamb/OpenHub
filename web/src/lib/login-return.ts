/** Router-internal paths only. Never navigate to an untrusted URL after login. */
export function safeLoginReturn(value: unknown): string {
  if (typeof value !== 'string' || value.length > 1024 || !value.startsWith('/') ||
      value.startsWith('//') || /[\\%#]/.test(value) ||
      [...value].some(c => c.charCodeAt(0) <= 32 || c.charCodeAt(0) === 127)) return '/agents'
  const url = new URL(value, 'https://dashboard.invalid')
  let path = url.pathname
  if (path.startsWith('/dashboard/')) path = path.slice('/dashboard'.length)
  if (!/^\/(?:agents|tasks|workflows)(?:\/[A-Za-z0-9_-]{1,128})?\/?$/.test(path) &&
      !/^\/(?:pi-devices|costs|dlq|health|locks|memory|settings|traces)\/?$/.test(path)) return '/agents'
  // Only the non-secret request ID needs to cross the login boundary.
  const pairing = url.searchParams.get('pairing')
  if (path === '/pi-devices' && pairing && /^[a-f0-9-]{36}$/.test(pairing)) {
    return `${path}?pairing=${pairing}`
  }
  return path
}
