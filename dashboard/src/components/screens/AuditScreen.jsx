import { useMemo, useState } from 'react'
import { Lock, RefreshCw, Search, ShieldCheck } from 'lucide-react'
import { EmptyState, Panel, StatusBadge } from '../ui/Primitives'
import { formatShortTime } from '../../utils/format'
import '../../styles/audit.css'

const CONTROLS = [
  ['Default-deny policy', 'An action that no rule allows is denied.'],
  ['Single-use approval tokens', 'Tokens expire and cannot be replayed after use.'],
  ['Hash-chained audit log', 'Editing a past row breaks the chain and is detected.'],
  ['Untrusted log handling', 'Log text is sanitized and given to agents as data only.'],
  ['Validated agent output', 'Unknown fields, targets and parameters are rejected.'],
]

function shortHash(h) {
  if (!h) return ''
  const s = String(h)
  return s.length > 16 ? `${s.slice(0, 8)}...${s.slice(-6)}` : s
}

function LiveStatus({ apiStatus, auditVerify, incidents }) {
  const waiting = incidents.filter((i) => i.status === 'awaiting_approval').length
  const expired = incidents.filter((i) => i.status === 'expired').length
  const rejected = incidents.filter((i) => i.status === 'rejected').length

  const keyBadge =
    apiStatus === 'ok' ? (
      <StatusBadge status="approved" label="Accepted" />
    ) : apiStatus === 'unauthorized' ? (
      <StatusBadge status="failed" label="Rejected (401)" />
    ) : (
      <StatusBadge status="unknown" label="Not checked" />
    )

  const chainBadge = !auditVerify ? (
    <StatusBadge status="unknown" label="Not checked" />
  ) : auditVerify.valid ? (
    <StatusBadge status="approved" label={`${auditVerify.checked_rows ?? 0} rows verified`} />
  ) : (
    <StatusBadge status="failed" label={`Broken at row ${auditVerify.first_broken_id}`} />
  )

  return (
    <dl className="aud-status">
      <div className="aud-status-row">
        <dt>Operator key</dt>
        <dd>{keyBadge}</dd>
      </div>
      <div className="aud-status-row">
        <dt>Audit chain</dt>
        <dd>{chainBadge}</dd>
      </div>
      <div className="aud-status-row">
        <dt>Approvals waiting</dt>
        <dd className="mono">{waiting}</dd>
      </div>
      <div className="aud-status-row">
        <dt>Expired approvals</dt>
        <dd className="mono">{expired}</dd>
      </div>
      <div className="aud-status-row">
        <dt>Rejected by operators</dt>
        <dd className="mono">{rejected}</dd>
      </div>
    </dl>
  )
}

export function AuditScreen({ approvalKey, auditLogs, auditVerify, onRefreshAudit, apiStatus = 'idle', incidents = [] }) {
  const [verdict, setVerdict] = useState('all')
  const [query, setQuery] = useState('')

  const verdicts = useMemo(() => {
    const set = new Set(auditLogs.map((r) => r.verdict).filter(Boolean))
    return ['all', ...Array.from(set).sort()]
  }, [auditLogs])

  const rows = useMemo(() => {
    const q = query.trim().toLowerCase()
    return auditLogs.filter((r) => {
      if (verdict !== 'all' && r.verdict !== verdict) return false
      if (!q) return true
      return `${r.action_type} ${r.deciding_rule}`.toLowerCase().includes(q)
    })
  }, [auditLogs, verdict, query])

  return (
    <div className="aud-layout">
      <Panel
        title={
          <>
            <ShieldCheck size={14} aria-hidden="true" />
            <span>Audit log</span>
          </>
        }
        meta={`${rows.length} of ${auditLogs.length}`}
        actions={
          <button type="button" className="btn" onClick={onRefreshAudit} disabled={!approvalKey}>
            <RefreshCw size={13} aria-hidden="true" />
            <span>Verify chain</span>
          </button>
        }
      >
        {auditVerify ? (
          <div className={`aud-chain ${auditVerify.valid ? 'ok' : 'bad'}`} role="status">
            <StatusBadge
              status={auditVerify.valid ? 'approved' : 'failed'}
              label={auditVerify.valid ? 'Chain valid' : `Chain broken at row ${auditVerify.first_broken_id}`}
            />
            <span className="aud-chain-detail">
              {auditVerify.checked_rows ?? 0} rows checked
              {auditVerify.head_hash ? (
                <>
                  {', head '}
                  <span className="mono" title={auditVerify.head_hash}>{shortHash(auditVerify.head_hash)}</span>
                </>
              ) : null}
              {!auditVerify.valid && auditVerify.reason ? `. ${auditVerify.reason}` : ''}
            </span>
          </div>
        ) : null}

        <div className="aud-toolbar">
          <label className="aud-select">
            <span>Decision</span>
            <select value={verdict} onChange={(e) => setVerdict(e.target.value)}>
              {verdicts.map((v) => (
                <option key={v} value={v}>
                  {v === 'all' ? 'All decisions' : v}
                </option>
              ))}
            </select>
          </label>
          <label className="aud-search">
            <Search size={13} aria-hidden="true" />
            <input
              type="search"
              placeholder="Filter by action or rule"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              aria-label="Filter audit entries"
            />
          </label>
        </div>

        {!approvalKey ? (
          <EmptyState message="Enter the operator key in the top bar to read the audit log." />
        ) : auditLogs.length === 0 ? (
          <EmptyState message="No decisions recorded yet. Every policy decision will appear here." />
        ) : rows.length === 0 ? (
          <EmptyState icon={Search} message="No entries match this filter." />
        ) : (
          <div className="data-table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>ID</th>
                  <th>Time</th>
                  <th>Action</th>
                  <th>Decision</th>
                  <th>Rule</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.id}>
                    <td className="mono">{row.id}</td>
                    <td className="mono">{formatShortTime(row.timestamp)}</td>
                    <td className="mono">{row.action_type}</td>
                    <td>
                      <StatusBadge status={row.verdict} />
                    </td>
                    <td className="mono">{row.deciding_rule}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      <div className="aud-side">
        <Panel
          title={
            <>
              <Lock size={14} aria-hidden="true" />
              <span>Live status</span>
            </>
          }
          meta="read from the running system"
        >
          <LiveStatus apiStatus={apiStatus} auditVerify={auditVerify} incidents={incidents} />
        </Panel>

        <Panel title="Built-in controls" meta="covered by automated tests, not a live check">
          <ul className="aud-controls">
            {CONTROLS.map(([name, text]) => (
              <li key={name}>
                <strong>{name}</strong>
                <span>{text}</span>
              </li>
            ))}
          </ul>
        </Panel>
      </div>
    </div>
  )
}
