export function formatCountdown(expiresAtIso, nowMs) {
  if (!expiresAtIso) return '\u2014'
  const exp = Date.parse(expiresAtIso)
  if (!Number.isFinite(exp)) return '\u2014'
  const diffSec = Math.floor((exp - nowMs) / 1000)
  if (diffSec <= 0) return 'Expired'
  const m = Math.floor(diffSec / 60)
  const s = diffSec % 60
  return m > 0 ? `${m}m ${String(s).padStart(2, '0')}s` : `${s}s`
}

export function formatShortTime(isoStr) {
  if (!isoStr) return '\u2014'
  try {
    return new Date(isoStr).toLocaleTimeString([], {
      hour12: false,
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    })
  } catch {
    return String(isoStr)
  }
}
