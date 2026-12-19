import { Activity } from 'lucide-react'
import { EmptyState, formatCountdown, Panel, ReversibleBadge, StatusBadge } from '../ui/Primitives'

export function IncidentsScreen({
  approvalKey,
  incidents,
  selectedId,
  incidentState,
  nowMs,
  onSelectIncident,
  onConfirm,
  onReject,
}) {
  return (
    <div className="split-master-detail">
      <Panel title="Incidents" meta={`${incidents.length}`}>
        {!approvalKey ? (
          <EmptyState message="Enter operator key to load incidents." />
        ) : incidents.length === 0 ? (
          <EmptyState message="No incidents available yet." />
        ) : (
          <div className="item-list">
            {[...incidents].reverse().map((inc) => (
              <button
                key={inc.incident_id}
                type="button"
                className={`list-card ${selectedId === inc.incident_id ? 'selected' : ''}`}
                onClick={() => onSelectIncident(inc.incident_id)}
              >
                <div className="list-card-main">
                  <span className="list-card-title">{inc.incident_id}</span>
                  <span className="list-card-sub">{inc.description}</span>
                </div>
                <div className="list-card-right">
                  <StatusBadge status={inc.status} />
                </div>
              </button>
            ))}
          </div>
        )}
      </Panel>

      <Panel
        title={
          <>
            <Activity size={14} aria-hidden="true" />
            <span>{incidentState ? incidentState.incident_id : 'Select an incident'}</span>
          </>
        }
        actions={incidentState ? <StatusBadge status={incidentState.status} /> : null}
      >
        {!incidentState ? (
          <EmptyState message="Select an incident from the list to view details." />
        ) : (
          <>
            <p style={{ color: 'var(--text-secondary)' }}>{incidentState.description}</p>
            {incidentState.status === 'awaiting_approval' && incidentState.proposed_action ? (
              <div className="notice-banner tone-amber">
                <div className="notice-left">
                  <span>
                    Pending: {incidentState.proposed_action.action_type} → {incidentState.proposed_action.target} · TTL{' '}
                    {formatCountdown(incidentState.approval_expires_at, nowMs)}
                  </span>
                  <ReversibleBadge reversible={incidentState.reversible} />
                </div>
                <div className="btn-row">
                  <button type="button" className="btn btn-success" onClick={() => onConfirm(incidentState.incident_id)}>
                    Approve
                  </button>
                  <button type="button" className="btn btn-danger" onClick={() => onReject(incidentState.incident_id)}>
                    Reject
                  </button>
                </div>
              </div>
            ) : null}
            <div className="log-box">
              {(incidentState.event_log || []).map((entry, idx) => (
                <div key={idx}>{String(entry)}</div>
              ))}
            </div>
          </>
        )}
      </Panel>
    </div>
  )
}
