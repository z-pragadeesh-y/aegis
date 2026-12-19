import {
  Activity,
  AlertTriangle,
  Ban,
  CheckCircle2,
  Clock,
  Info,
  RotateCcw,
  ShieldAlert,
  XCircle,
} from 'lucide-react'

const STATUS_META = {
  done: { tone: 'green', label: 'done', Icon: CheckCircle2 },
  recovered: { tone: 'green', label: 'recovered', Icon: CheckCircle2 },
  healthy: { tone: 'green', label: 'healthy', Icon: CheckCircle2 },
  approved: { tone: 'green', label: 'approved', Icon: CheckCircle2 },
  'auto-approve': { tone: 'green', label: 'auto-approve', Icon: CheckCircle2 },
  awaiting_approval: { tone: 'amber', label: 'awaiting approval', Icon: Clock },
  'needs-approval': { tone: 'amber', label: 'needs approval', Icon: Clock },
  detecting: { tone: 'cyan', label: 'detecting', Icon: Activity },
  proposing_action: { tone: 'cyan', label: 'proposing action', Icon: Activity },
  executing_action: { tone: 'cyan', label: 'executing action', Icon: Activity },
  remediating: { tone: 'cyan', label: 'remediating', Icon: Activity },
  verifying: { tone: 'cyan', label: 'verifying', Icon: Activity },
  communicating: { tone: 'cyan', label: 'communicating', Icon: Activity },
  rolled_back: { tone: 'amber', label: 'rolled back', Icon: RotateCcw },
  unstable: { tone: 'amber', label: 'unstable', Icon: AlertTriangle },
  interrupted: { tone: 'amber', label: 'interrupted', Icon: AlertTriangle },
  expired: { tone: 'amber', label: 'expired', Icon: Clock },
  degraded: { tone: 'amber', label: 'degraded', Icon: AlertTriangle },
  failed: { tone: 'red', label: 'failed', Icon: XCircle },
  not_recovered: { tone: 'red', label: 'not recovered', Icon: XCircle },
  rejected: { tone: 'red', label: 'rejected', Icon: Ban },
  deny: { tone: 'red', label: 'deny', Icon: Ban },
  unhealthy: { tone: 'red', label: 'unhealthy', Icon: XCircle },
}

export function Panel({ title, meta, actions, children, className = '' }) {
  return (
    <section className={`panel ${className}`.trim()}>
      {(title || meta || actions) && (
        <header className="panel-header">
          <div className="panel-title">{title}</div>
          <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
            {meta ? <span className="panel-meta">{meta}</span> : null}
            {actions}
          </div>
        </header>
      )}
      {children}
    </section>
  )
}

export function StatusBadge({ status, label }) {
  const key = String(status || 'unknown').toLowerCase()
  const meta = STATUS_META[key] || { tone: 'neutral', label: key || 'unknown', Icon: Info }
  const IconComp = meta.Icon
  return (
    <span className={`status-badge tone-${meta.tone}`}>
      <IconComp size={12} aria-hidden="true" />
      <span>{label || meta.label}</span>
    </span>
  )
}

export function ConfidenceBadge({ confidence }) {
  const raw = String(confidence || '').toLowerCase()
  const norm = raw === 'high' || raw === 'medium' || raw === 'low' ? raw : raw || 'unknown'
  const tone = norm === 'high' ? 'green' : norm === 'medium' ? 'amber' : norm === 'low' ? 'red' : 'neutral'
  return (
    <span className={`status-badge tone-${tone}`}>
      <ShieldAlert size={12} aria-hidden="true" />
      <span>conf: {norm}</span>
    </span>
  )
}

export function ReversibleBadge({ reversible }) {
  if (reversible === null || reversible === undefined) {
    return null
  }
  return reversible ? (
    <span className="status-badge tone-cyan">
      <RotateCcw size={12} aria-hidden="true" />
      <span>Reversible</span>
    </span>
  ) : (
    <span className="status-badge tone-amber">
      <AlertTriangle size={12} aria-hidden="true" />
      <span>Irreversible</span>
    </span>
  )
}

export function MetricTile({ label, value, sub, icon: IconComp }) {
  return (
    <div className="metric-tile">
      <div className="metric-tile-label">
        <span>{label}</span>
        {IconComp ? <IconComp size={14} aria-hidden="true" /> : null}
      </div>
      <div className="metric-tile-value">{value}</div>
      {sub ? <div className="metric-tile-sub">{sub}</div> : null}
    </div>
  )
}

export function EmptyState({ icon: IconComp = Info, message }) {
  return (
    <div className="empty-state" role="status">
      <IconComp size={18} aria-hidden="true" />
      <span>{message}</span>
    </div>
  )
}

export function NoticeBanner({ tone = 'cyan', icon: IconComp = Info, message, action }) {
  if (!message) return null
  return (
    <div className={`notice-banner tone-${tone}`} role="status">
      <div className="notice-left">
        <IconComp size={15} aria-hidden="true" />
        <span>{message}</span>
      </div>
      {action || null}
    </div>
  )
}

export function formatCountdown(expiresAtIso, nowMs) {
  if (!expiresAtIso) return '—'
  const exp = Date.parse(expiresAtIso)
  if (!Number.isFinite(exp)) return '—'
  const diffSec = Math.floor((exp - nowMs) / 1000)
  if (diffSec <= 0) return 'Expired'
  const m = Math.floor(diffSec / 60)
  const s = diffSec % 60
  return m > 0 ? `${m}m ${String(s).padStart(2, '0')}s` : `${s}s`
}

export function formatShortTime(isoStr) {
  if (!isoStr) return '—'
  try {
    return new Date(isoStr).toLocaleTimeString([], { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' })
  } catch {
    return isoStr
  }
}
