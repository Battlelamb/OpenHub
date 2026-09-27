import { describe, it, expect } from 'vitest'
import { safeLoginReturn } from './login-return'

const id = '11111111-1111-4111-8111-111111111111'
describe('safe dashboard login return', () => {
  it('preserves only a valid non-secret pairing ID through the dashboard basepath', () => {
    expect(safeLoginReturn(`/dashboard/pi-devices?pairing=${id}`)).toBe(`/pi-devices?pairing=${id}`)
    expect(safeLoginReturn(`/pi-devices?pairing=${id}&redirect=https://evil.test`)).toBe(`/pi-devices?pairing=${id}`)
    expect(safeLoginReturn('/tasks/abc-123')).toBe('/tasks/abc-123')
    expect(safeLoginReturn('/pi-devices?pairing=bad')).toBe('/pi-devices')
  })
  it.each([undefined, 42, 'https://evil.test', '//evil.test', '/\\evil.test', '/%2f%2fevil.test',
    '/dashboard/../../login', '/login', '/agents#javascript:alert(1)', '/agents\n', '/unknown', '/pi-devices?pairing=%0a'])(
    'rejects unsafe or unrecognized return value %s', (value) => expect(safeLoginReturn(value)).toBe('/agents'))
})
