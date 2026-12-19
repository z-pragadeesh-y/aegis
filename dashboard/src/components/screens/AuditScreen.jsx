import { RefreshCw, ShieldCheck } from 'lucide-react'
import { EmptyState, formatShortTime, Panel, StatusBadge } from '../ui/Primitives'

export function AuditScreen({ approvalKey, auditLogs, auditVerify, onRefreshAudit }) {
  return (
    <Panel
      title={
        <>
          <ShieldCheck size={14} aria-hidden="true" />
          <span>Audit Log ({auditLogs.length})</span>
        </>
      }
      actions={
        <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
          {auditVerify ? (
            <StatusBadge
              status={auditVerify.valid ? 'approved' : 'failed'}
              label={auditVerify.valid ? `Chain Valid (${auditVerify.checked_rows || 0})` : `Broken at #${auditVerify.first_broken_id}`}
            />
          ) : null}
          <button type="button" className="btn" onClick={onRefreshAudit} disabled={!approvalKey}>
            <RefreshCw size={13} aria-hidden="true" />
            <span>Verify Chain</span>
          </button>
        </div>
      }
    >
      {!approvalKey ? (
        <EmptyState message="Enter operator X-Aegis-Key to view Policy Gateway audit entries." />
      ) : auditLogs.length === 0 ? (
        <EmptyState message="No audit entries recorded yet." />
      ) : (
        <div className="data-table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>ID</th>
                <th>Time</th>
                <th>Action</th>
                <th>Verdict</th>
                <th>Rule</th>
              </tr>
            </thead>
            <tbody>
              {auditLogs.map((row) => (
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
  )
}
