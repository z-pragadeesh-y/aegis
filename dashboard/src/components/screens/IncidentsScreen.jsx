import { useMemo, useState } from 'react'
import {
  Activity,
  AlertTriangle,
  Check,
  FileText,
  History,
  Search,
  ShieldAlert,
  Stethoscope,
  X,
  Zap,
} from 'lucide-react'
import { ConfidenceBadge, EmptyState, NoticeBanner, Panel, ReversibleBadge, StatusBadge } from '../ui/Primitives'
import { formatCountdown, formatShortTime } from '../../utils/format'
import '../../styles/incidents.css'

const ACTIVE_STATUSES = new Set([
  'detecting',
  'proposing_action',
  'executing_action',
  'remediating',
  'verifying',
  'communicating',
])
const PROBLEM_STATUSES = new Set(['failed', 'rejected', 'expired', 'interrupted'])

const FILTERS = [
  { id: 'all', label: 'All', test: () => true },
  { id: 'action', label: 'Needs approval', test: (s) => s === 'awaiting_approval' },
  { id: 'active', label: 'Running', test: (s) => ACTIVE_STATUSES.has(s) },
  { id: 'done', label: 'Done', test: (s) => s === 'done' },
  { id: 'problem', label: 'Problems', test: (s) => PROBLEM_STATUSES.has(s) },
]

const TERMINAL_NOTES = {
  rejected: 'Rejected by an operator. Nothing was executed.',
  expired: 'The approval window closed. Nothing was executed.',
  interrupted: 'Aegis restarted while this incident was running. The action was not repeated.',
  failed: 'This incident failed. The timeline below shows where.',
}

function IncidentList({ approvalKey, incidents, selectedId, onSelectIncident }) {
  const [filter, setFilter] = useState('all')
  const [query, setQuery] = useState('')

  const visible = useMemo(() => {
    const f = FILTERS.find((x) => x.id === filter) || FILTERS[0]
    const q = query.trim().toLowerCase()
    return [...incidents]
      .reverse()
      .filter((inc) => f.test(inc.status))
      .filter((inc) => {
        if (!q) return true
        const hay = `${inc.incident_id} ${inc.description || ''} ${inc.diagnosis?.root_cause_service || ''}`
        return hay.toLowerCase().includes(q)
      })
  }, [incidents, filter, query])

  return (
    <Panel title="Incidents" meta={`${visible.length} of ${incidents.length}`}>
      <div className="inc-filters" role="group" aria-label="Filter incidents by status">
        {FILTERS.map((f) => (
          <button
            key={f.id}
            type="button"
            className={`inc-filter ${filter === f.id ? 'active' : ''}`}
            aria-pressed={filter === f.id}
            onClick={() => setFilter(f.id)}
          >
            {f.label}
          </button>
        ))}
      </div>
      <label className="inc-search">
        <Search size={13} aria-hidden="true" />
        <input
          type="search"
          placeholder="Search by id, description or service"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          aria-label="Search incidents"
        />
      </label>

      {!approvalKey ? (
        <EmptyState message="Enter the operator key in the top bar to load incidents." />
      ) : incidents.length === 0 ? (
        <EmptyState message="No incidents yet. Inject a fault from the Overview screen to start one." />
      ) : visible.length === 0 ? (
        <EmptyState icon={Search} message="No incidents match this filter." />
      ) : (
        <div className="item-list">
          {visible.map((inc) => (
            <button
              key={inc.incident_id}
              type="button"
              className={`list-card ${selectedId === inc.incident_id ? 'selected' : ''}`}
              onClick={() => onSelectIncident(inc.incident_id)}
              aria-current={selectedId === inc.incident_id ? 'true' : undefined}
            >
              <div className="list-card-main">
                <span className="list-card-title">{inc.incident_id}</span>
                <span className="list-card-sub">
                  {inc.diagnosis?.root_cause_service
                    ? `Root cause: ${inc.diagnosis.root_cause_service}`
                    : inc.description}
                </span>
              </div>
              <div className="list-card-right">
                <StatusBadge status={inc.status} />
                {inc.diagnosis?.confidence ? <ConfidenceBadge confidence={inc.diagnosis.confidence} /> : null}
              </div>
            </button>
          ))}
        </div>
      )}
    </Panel>
  )
}

function Timeline({ entries }) {
  if (!entries || entries.length === 0) {
    return <EmptyState icon={History} message="No events recorded yet." />
  }
  return (
    <ol className="inc-timeline">
      {entries.map((entry, idx) => (
        <li key={idx} className="inc-timeline-item">
          <span className="inc-timeline-dot" aria-hidden="true" />
          <span className="inc-timeline-text">{String(entry)}</span>
        </li>
      ))}
    </ol>
  )
}

function DetectivePanel({ state }) {
  const d = state.diagnosis
  if (!d) {
    return (
      <Panel title={<><Stethoscope size={14} aria-hidden="true" /><span>Diagnosis</span></>}>
        <EmptyState
          icon={Stethoscope}
          message={
            state.recalled_memory_point_id
              ? 'Skipped: a verified past fix matched, so no new diagnosis was needed.'
              : 'No diagnosis yet.'
          }
        />
      </Panel>
    )
  }
  const evidence = Array.isArray(d.evidence) ? d.evidence : []
  const affected = (Array.isArray(d.affected_services) ? d.affected_services : []).filter((s) => s !== d.root_cause_service)
  const alternatives = Array.isArray(d.alternatives) ? d.alternatives : []

  return (
    <Panel
      title={<><Stethoscope size={14} aria-hidden="true" /><span>Diagnosis</span></>}
      actions={<ConfidenceBadge confidence={d.confidence} />}
    >
      <div className="inc-root-cause">
        <div className="inc-kv">
          <span className="inc-k">Root cause service</span>
          <span className="inc-v mono">{d.root_cause_service || 'unknown'}</span>
        </div>
        <p className="inc-prose">{d.root_cause || 'No root cause text.'}</p>
        {affected.length > 0 ? (
          <div className="inc-kv">
            <span className="inc-k">Also affected</span>
            <span className="inc-v mono">{affected.join(', ')}</span>
          </div>
        ) : null}
      </div>

      <h3 className="inc-subhead">Evidence ({evidence.length} checked against real telemetry)</h3>
      {evidence.length === 0 ? (
        <EmptyState icon={AlertTriangle} message="No evidence survived the check." />
      ) : (
        <ul className="inc-evidence">
          {evidence.map((ev, idx) => (
            <li key={idx} className="inc-evidence-item">
              <div className="inc-evidence-head">
                <span className={`inc-chip chip-${ev.source === 'metric' ? 'cyan' : 'neutral'}`}>
                  {ev.source || 'source'}
                </span>
                <span className="mono inc-evidence-service">{ev.service}</span>
              </div>
              <pre className="inc-quote">{String(ev.quote_or_field ?? '')}</pre>
              {ev.why ? <p className="inc-why">{ev.why}</p> : null}
            </li>
          ))}
        </ul>
      )}

      {alternatives.length > 0 ? (
        <>
          <h3 className="inc-subhead">Other explanations considered</h3>
          <ul className="inc-plain-list">
            {alternatives.map((alt, idx) => (
              <li key={idx}>{String(alt)}</li>
            ))}
          </ul>
        </>
      ) : null}
    </Panel>
  )
}

function ActionPanel({ state, approvalKey, nowMs, onConfirm, onReject }) {
  const [confirming, setConfirming] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const action = state.proposed_action
  const verdict = state.policy_verdict
  const pending = state.status === 'awaiting_approval'
  const countdown = formatCountdown(state.approval_expires_at, nowMs)
  const expired = pending && countdown === 'Expired'

  let disabledReason = ''
  if (!approvalKey) disabledReason = 'Enter the operator key to approve or reject.'
  else if (expired) disabledReason = 'The approval window has closed.'

  const decide = async (kind) => {
    setBusy(true)
    setError('')
    try {
      if (kind === 'approve') await onConfirm(state.incident_id)
      else await onReject(state.incident_id)
      setConfirming(null)
    } catch (err) {
      setError(err.message || 'Request failed')
    } finally {
      setBusy(false)
    }
  }

  return (
    <Panel
      title={<><Zap size={14} aria-hidden="true" /><span>Proposed action</span></>}
      actions={action ? <ReversibleBadge reversible={state.reversible} /> : null}
    >
      {!action ? (
        <EmptyState icon={Zap} message="No action proposed yet." />
      ) : (
        <>
          <div className="inc-action-head">
            <span className="inc-action-name mono">{action.action_type}</span>
            <span className="inc-action-target">
              on <strong className="mono">{action.target || 'n/a'}</strong>
            </span>
          </div>
          {action.reasoning ? <p className="inc-prose">{action.reasoning}</p> : null}
          {verdict ? (
            <div className="inc-kv">
              <span className="inc-k">Policy decision</span>
              <span className="inc-v">
                <StatusBadge status={verdict.verdict} />
                {verdict.deciding_rule ? <span className="mono inc-rule"> {verdict.deciding_rule}</span> : null}
              </span>
            </div>
          ) : null}
        </>
      )}

      {pending && action ? (
        <div className="inc-approval" role="group" aria-label="Approval">
          <div className="inc-approval-top">
            <span>Awaiting your decision</span>
            <span className={`inc-countdown ${expired ? 'expired' : ''}`} aria-live="off">
              {expired ? 'Expired' : `${countdown} left`}
            </span>
          </div>
          {state.reversible === false ? (
            <p className="inc-warn">
              This action cannot be undone. If it fails, Aegis cannot restore the previous state.
            </p>
          ) : null}

          {confirming ? (
            <div className="inc-confirm-row">
              <span>{confirming === 'approve' ? 'Run this action now?' : 'Reject and discard this action?'}</span>
              <button
                type="button"
                className={`btn ${confirming === 'approve' ? 'btn-success' : 'btn-danger'}`}
                disabled={busy || Boolean(disabledReason)}
                onClick={() => decide(confirming)}
              >
                {busy ? 'Working...' : confirming === 'approve' ? 'Yes, approve' : 'Yes, reject'}
              </button>
              <button type="button" className="btn" disabled={busy} onClick={() => setConfirming(null)}>
                Cancel
              </button>
            </div>
          ) : (
            <div className="btn-row">
              <button
                type="button"
                className="btn btn-success"
                disabled={Boolean(disabledReason)}
                onClick={() => setConfirming('approve')}
              >
                <Check size={13} aria-hidden="true" />
                <span>Approve</span>
              </button>
              <button
                type="button"
                className="btn btn-danger"
                disabled={Boolean(disabledReason)}
                onClick={() => setConfirming('reject')}
              >
                <X size={13} aria-hidden="true" />
                <span>Reject</span>
              </button>
            </div>
          )}
          {disabledReason ? <p className="inc-hint">{disabledReason}</p> : null}
          {error ? <p className="inc-error" role="alert">{error}</p> : null}
        </div>
      ) : null}
    </Panel>
  )
}

function VerificationPanel({ state }) {
  const v = state.verification
  if (!v) return null
  const outcome = v.outcome || v.status || 'unknown'
  const sampleCount = Array.isArray(v.samples) ? v.samples.length : v.samples
  const rows = []
  if (sampleCount !== undefined && sampleCount !== null) rows.push(['Health checks taken', String(sampleCount)])
  if (typeof v.time_to_recover_seconds === 'number') {
    rows.push(['Time to verified recovery', `${v.time_to_recover_seconds.toFixed(1)} s`])
  }
  if (typeof v.before_error_rate === 'number') {
    rows.push(['Error rate before', `${(v.before_error_rate * 100).toFixed(1)}%`])
  }
  if (typeof v.after_error_rate === 'number') {
    rows.push(['Error rate after', `${(v.after_error_rate * 100).toFixed(1)}%`])
  }

  return (
    <Panel
      title={<><ShieldAlert size={14} aria-hidden="true" /><span>Verification</span></>}
      actions={<StatusBadge status={outcome} />}
    >
      {outcome === 'rolled_back' ? (
        <NoticeBanner
          tone="amber"
          icon={AlertTriangle}
          message="The action made things worse, so Aegis restored the previous state automatically."
        />
      ) : null}
      {outcome === 'not_recovered' ? (
        <NoticeBanner tone="red" icon={AlertTriangle} message="The service did not recover after the action." />
      ) : null}
      {rows.length > 0 ? (
        <div className="inc-kv-grid">
          {rows.map(([k, val]) => (
            <div className="inc-kv" key={k}>
              <span className="inc-k">{k}</span>
              <span className="inc-v mono">{val}</span>
            </div>
          ))}
        </div>
      ) : (
        <p className="inc-hint">Recovery is judged by repeated health probes over a stability window, not by the model.</p>
      )}
      {v.rollback_detail ? (
        <details className="inc-details">
          <summary>Rollback detail</summary>
          <pre className="inc-quote">{JSON.stringify(v.rollback_detail, null, 2)}</pre>
        </details>
      ) : null}
    </Panel>
  )
}

function IncidentDetail({ state, approvalKey, nowMs, onConfirm, onReject }) {
  const note = TERMINAL_NOTES[state.status]
  return (
    <div className="inc-detail">
      <div className="inc-detail-head">
        <p className="inc-prose">{state.description}</p>
        <span className="inc-updated">Updated {formatShortTime(state.updated_at)}</span>
      </div>

      {note ? <NoticeBanner tone={state.status === 'failed' ? 'red' : 'amber'} icon={AlertTriangle} message={note} /> : null}

      {state.needs_human_review ? (
        <NoticeBanner
          tone="amber"
          icon={ShieldAlert}
          message="Low confidence: the evidence did not support a firm diagnosis. Review before approving. This incident will not be saved to memory."
        />
      ) : null}

      {state.recalled_memory_point_id ? (
        <NoticeBanner
          tone="cyan"
          icon={Zap}
          message="Fast path: a verified past fix matched these symptoms, so diagnosis and planning were skipped. Approval is still required."
        />
      ) : null}

      <DetectivePanel state={state} />
      <ActionPanel
        key={`${state.incident_id}-${state.status}`}
        state={state}
        approvalKey={approvalKey}
        nowMs={nowMs}
        onConfirm={onConfirm}
        onReject={onReject}
      />
      <VerificationPanel state={state} />

      <Panel title={<><History size={14} aria-hidden="true" /><span>Timeline</span></>} meta={`${(state.event_log || []).length} events`}>
        <Timeline entries={state.event_log} />
      </Panel>

      {state.postmortem ? (
        <Panel title={<><FileText size={14} aria-hidden="true" /><span>Postmortem</span></>}>
          <details className="inc-details">
            <summary>Show postmortem</summary>
            <pre className="inc-postmortem">{String(state.postmortem)}</pre>
          </details>
        </Panel>
      ) : null}
    </div>
  )
}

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
      <IncidentList
        approvalKey={approvalKey}
        incidents={incidents}
        selectedId={selectedId}
        onSelectIncident={onSelectIncident}
      />

      <div className="inc-detail-col">
        <div className="inc-detail-title">
          <Activity size={14} aria-hidden="true" />
          <span>{incidentState ? incidentState.incident_id : 'Incident details'}</span>
          {incidentState ? <StatusBadge status={incidentState.status} /> : null}
        </div>
        {!incidentState ? (
          <EmptyState message="Select an incident from the list to investigate it." />
        ) : (
          <IncidentDetail
            state={incidentState}
            approvalKey={approvalKey}
            nowMs={nowMs}
            onConfirm={onConfirm}
            onReject={onReject}
          />
        )}
      </div>
    </div>
  )
}
