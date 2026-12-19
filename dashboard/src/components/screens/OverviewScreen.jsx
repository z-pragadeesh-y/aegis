import { useMemo, useState } from 'react'
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Clock,
  Cpu,
  Flame,
  Play,
  RotateCcw,
  Server,
} from 'lucide-react'
import { EmptyState, MetricTile, NoticeBanner, Panel, ReversibleBadge, StatusBadge } from '../ui/Primitives'
import { formatCountdown, formatShortTime } from '../../utils/format'

const TERMINAL_STATUSES = new Set(['done', 'failed', 'expired', 'rejected', 'interrupted'])
const CORE_SERVICES = ['web', 'orders', 'store']

function nextIncidentId() {
  return `inc-ui-${Math.floor(Math.random() * 8999 + 1000)}`
}

const INITIAL_FORM_INCIDENT_ID = nextIncidentId()

function getServiceHealthStatus(svcData) {
  if (!svcData) return 'unknown'
  if (svcData.state && svcData.state !== 'running') return 'unhealthy'
  if (svcData.oom_killed) return 'unhealthy'
  if (svcData.network_connected === false || svcData.health_ok === false) return 'unhealthy'
  if ((svcData.error_rate || 0) >= 0.25 || (svcData.health_latency_ms || 0) >= 250) return 'degraded'
  if ((svcData.cpu_percent || 0) >= 75 || (svcData.error_rate || 0) > 0) return 'degraded'
  return 'healthy'
}

export function OverviewScreen({
  approvalKey,
  incidents,
  targetData,
  llmCounters,
  nowMs,
  onSelectIncident,
  onInjectFault,
  onResetLab,
  onCreateIncident,
}) {
  const availableFaults = targetData?.available_faults || []
  const targetMode = targetData?.target_mode || ''
  const snapshot = targetData?.snapshot || null
  const servicesMap = snapshot?.services || null

  const [faultType, setFaultType] = useState('')
  const [targetService, setTargetService] = useState('')
  const [severity, setSeverity] = useState('1.0')
  const [incidentIdInput, setIncidentIdInput] = useState(INITIAL_FORM_INCIDENT_ID)
  const [descriptionInput, setDescriptionInput] = useState(
    'Automated monitoring alert: checkout error rate and latency elevated',
  )
  const [busyAction, setBusyAction] = useState('')
  const [feedback, setFeedback] = useState(null)

  const effectiveFault = faultType && availableFaults.includes(faultType) ? faultType : (availableFaults[0] || '')

  const metrics = useMemo(() => {
    const active = incidents.filter((i) => !TERMINAL_STATUSES.has(i.status)).length
    const pending = incidents.filter((i) => i.status === 'awaiting_approval')
    const recovered = incidents.filter(
      (i) => i.status === 'done' && (!i.verification || i.verification.outcome === 'recovered'),
    ).length
    const totalLlm = llmCounters
      ? (llmCounters.detective_calls || 0) +
        (llmCounters.remediator_calls || 0) +
        (llmCounters.verifier_calls || 0) +
        (llmCounters.communicator_calls || 0)
      : null
    const breakdown = llmCounters
      ? `D:${llmCounters.detective_calls || 0} R:${llmCounters.remediator_calls || 0} V:${llmCounters.verifier_calls || 0} C:${llmCounters.communicator_calls || 0}`
      : null
    return { active, pending, recovered, totalLlm, breakdown }
  }, [incidents, llmCounters])

  const recentIncidents = useMemo(() => [...incidents].reverse().slice(0, 8), [incidents])

  const handleInject = async () => {
    if (!effectiveFault) return
    setBusyAction('inject')
    setFeedback(null)
    try {
      const res = await onInjectFault({
        faultType: effectiveFault,
        incidentId: incidentIdInput,
        service: targetMode === 'docker' ? targetService : '',
        severity: Number(severity) || 1.0,
      })
      const targetInfo = res?.target_service ? ` on ${res.target_service}` : ''
      setFeedback({ tone: 'green', message: `Injected '${effectiveFault}'${targetInfo} cleanly.` })
    } catch (err) {
      setFeedback({ tone: 'red', message: `Fault injection failed: ${err.message}` })
    } finally {
      setBusyAction('')
    }
  }

  const handleReset = async () => {
    setBusyAction('reset')
    setFeedback(null)
    try {
      await onResetLab(incidentIdInput)
      setFeedback({ tone: 'green', message: 'Target lab reset to healthy baseline.' })
    } catch (err) {
      setFeedback({ tone: 'red', message: `Lab reset failed: ${err.message}` })
    } finally {
      setBusyAction('')
    }
  }

  const handleTriggerIncident = async (e) => {
    e.preventDefault()
    if (!incidentIdInput.trim() || !descriptionInput.trim()) return
    setBusyAction('trigger')
    setFeedback(null)
    try {
      const created = await onCreateIncident({
        incident_id: incidentIdInput.trim(),
        description: descriptionInput.trim(),
      })
      setIncidentIdInput(nextIncidentId())
      setFeedback({ tone: 'cyan', message: `Created incident '${created.incident_id}'.` })
      onSelectIncident(created.incident_id)
    } catch (err) {
      setFeedback({ tone: 'red', message: `Trigger incident failed: ${err.message}` })
    } finally {
      setBusyAction('')
    }
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--sp-3)' }}>
      {/* Summary tiles computed strictly from API data */}
      <div className="tiles-grid">
        <MetricTile
          label="Active Incidents"
          value={approvalKey ? metrics.active : '—'}
          sub={approvalKey ? `${incidents.length} total tracked` : 'Key required'}
          icon={Activity}
        />
        <MetricTile
          label="Pending Approvals"
          value={approvalKey ? metrics.pending.length : '—'}
          sub={metrics.pending.length > 0 ? 'Operator confirmation needed' : 'None awaiting action'}
          icon={Clock}
        />
        <MetricTile
          label="Recovered Incidents"
          value={approvalKey ? metrics.recovered : '—'}
          sub="Verified resolved"
          icon={CheckCircle2}
        />
        <MetricTile
          label="LLM Calls"
          value={metrics.totalLlm !== null ? metrics.totalLlm : '—'}
          sub={metrics.breakdown || 'Awaiting /llm-call-counters'}
          icon={Cpu}
        />
      </div>

      {/* Service Health Cards */}
      <Panel
        title={
          <>
            <Server size={14} aria-hidden="true" />
            <span>Service Health Telemetry</span>
          </>
        }
        meta={snapshot?.timestamp ? `Snapshot ${formatShortTime(snapshot.timestamp)}` : 'No snapshot'}
      >
        {!approvalKey ? (
          <EmptyState message="Enter the operator X-Aegis-Key in the top bar to load live telemetry." />
        ) : !snapshot ? (
          <EmptyState message="No telemetry snapshot returned yet." />
        ) : !servicesMap ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--sp-2)' }}>
            <NoticeBanner
              tone="cyan"
              message="Running in flat 'sim' target mode; per-container telemetry requires AEGIS_TARGET=docker."
            />
            <div className="services-grid">
              <div className="service-card">
                <div className="service-card-top">
                  <span className="service-name">target_system (sim)</span>
                  <StatusBadge status={snapshot.status || 'unknown'} />
                </div>
                <div className="kv-grid">
                  <div className="kv-item">
                    <span className="kv-label">CPU</span>
                    <span className="kv-val">{snapshot.cpu_percent ?? '—'}%</span>
                  </div>
                  <div className="kv-item">
                    <span className="kv-label">Memory</span>
                    <span className="kv-val">{snapshot.memory_percent ?? '—'}%</span>
                  </div>
                  <div className="kv-item">
                    <span className="kv-label">Error Rate</span>
                    <span className="kv-val">{snapshot.error_rate ?? '—'}</span>
                  </div>
                  <div className="kv-item">
                    <span className="kv-label">Response Time</span>
                    <span className="kv-val">{snapshot.response_time_ms ?? '—'} ms</span>
                  </div>
                </div>
              </div>
            </div>
          </div>
        ) : (
          <div className="services-grid">
            {CORE_SERVICES.map((svcName) => {
              const s = servicesMap[svcName]
              if (!s) {
                return (
                  <div key={svcName} className="service-card">
                    <div className="service-card-top">
                      <span className="service-name">{svcName}</span>
                      <StatusBadge status="unknown" label="missing" />
                    </div>
                    <span style={{ color: 'var(--text-muted)', fontSize: '12px' }}>No data in snapshot</span>
                  </div>
                )
              }
              const healthStatus = getServiceHealthStatus(s)
              const errPct = typeof s.error_rate === 'number' ? `${(s.error_rate * 100).toFixed(1)}%` : '—'
              return (
                <div key={svcName} className="service-card">
                  <div className="service-card-top">
                    <span className="service-name">{svcName}</span>
                    <div style={{ display: 'flex', gap: '6px', alignItems: 'center' }}>
                      {s.oom_killed ? <StatusBadge status="unhealthy" label="OOM" /> : null}
                      <StatusBadge status={healthStatus} />
                    </div>
                  </div>
                  <div className="kv-grid">
                    <div className="kv-item">
                      <span className="kv-label">State / Image</span>
                      <span className="kv-val">
                        {s.state || '—'} · {s.image_version || '—'}
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Health Probe</span>
                      <span className="kv-val">
                        {s.health_ok ? 'OK' : 'FAIL'} ({s.health_status_code ?? '—'}) ·{' '}
                        {s.health_latency_ms !== null && s.health_latency_ms !== undefined
                          ? `${s.health_latency_ms}ms`
                          : '—'}
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">CPU / Memory</span>
                      <span className="kv-val">
                        {s.cpu_percent ?? '—'}% · {s.memory_percent ?? '—'}%
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Errors / Restarts</span>
                      <span className="kv-val">
                        {errPct} · {s.restart_count ?? 0} restarts
                      </span>
                    </div>
                  </div>
                </div>
              )
            })}
          </div>
        )}
      </Panel>

      {/* Pending Approvals + Recent Incidents vs Lab Controls */}
      <div className="overview-split">
        <div className="overview-stack">
          <Panel
            title={
              <>
                <AlertTriangle size={14} aria-hidden="true" />
                <span>Pending Approvals</span>
              </>
            }
            meta={`${metrics.pending.length} awaiting`}
          >
            {metrics.pending.length === 0 ? (
              <EmptyState message="No remediation actions awaiting operator approval." />
            ) : (
              <div className="item-list">
                {metrics.pending.map((inc) => (
                  <button
                    key={inc.incident_id}
                    type="button"
                    className="list-card"
                    onClick={() => onSelectIncident(inc.incident_id)}
                  >
                    <div className="list-card-main">
                      <span className="list-card-title">
                        {inc.proposed_action?.action_type || 'unknown_action'} →{' '}
                        {inc.proposed_action?.target || 'unknown'}
                      </span>
                      <span className="list-card-sub">
                        {inc.incident_id} · {inc.proposed_action?.reasoning || inc.description}
                      </span>
                    </div>
                    <div className="list-card-right">
                      <ReversibleBadge reversible={inc.reversible} />
                      <span className="panel-meta">
                        TTL: {formatCountdown(inc.approval_expires_at, nowMs)}
                      </span>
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
                <span>Recent Incidents</span>
              </>
            }
            meta={`${incidents.length} total`}
          >
            {recentIncidents.length === 0 ? (
              <EmptyState message="No incidents recorded yet. Inject a fault and trigger an incident to begin." />
            ) : (
              <div className="item-list">
                {recentIncidents.map((inc) => (
                  <button
                    key={inc.incident_id}
                    type="button"
                    className="list-card"
                    onClick={() => onSelectIncident(inc.incident_id)}
                  >
                    <div className="list-card-main">
                      <span className="list-card-title">{inc.incident_id}</span>
                      <span className="list-card-sub">{inc.description}</span>
                    </div>
                    <div className="list-card-right">
                      <StatusBadge status={inc.status} />
                      <span className="panel-meta">
                        {inc.diagnosis?.root_cause_service
                          ? `root: ${inc.diagnosis.root_cause_service}`
                          : formatShortTime(inc.updated_at || inc.created_at)}
                      </span>
                    </div>
                  </button>
                ))}
              </div>
            )}
          </Panel>
        </div>

        {/* Lab Controls */}
        <Panel
          title={
            <>
              <Flame size={14} aria-hidden="true" />
              <span>Lab Controls</span>
            </>
          }
          meta={targetMode ? `mode=${targetMode}` : 'disconnected'}
        >
          {feedback ? <NoticeBanner tone={feedback.tone} message={feedback.message} /> : null}

          <form onSubmit={handleTriggerIncident} style={{ display: 'flex', flexDirection: 'column', gap: 'var(--sp-3)' }}>
            <div className="form-grid">
              <div className="form-field">
                <label className="form-label" htmlFor="lab-fault-type">
                  Fault Type
                </label>
                <select
                  id="lab-fault-type"
                  className="input-control mono"
                  value={effectiveFault}
                  onChange={(e) => setFaultType(e.target.value)}
                  disabled={!approvalKey || availableFaults.length === 0}
                >
                  {availableFaults.length === 0 ? (
                    <option value="">No faults loaded</option>
                  ) : (
                    availableFaults.map((f) => (
                      <option key={f} value={f}>
                        {f}
                      </option>
                    ))
                  )}
                </select>
              </div>

              <div className="form-field">
                <label className="form-label" htmlFor="lab-service-target">
                  Service (optional)
                </label>
                <select
                  id="lab-service-target"
                  className="input-control mono"
                  value={targetService}
                  onChange={(e) => setTargetService(e.target.value)}
                  disabled={!approvalKey || targetMode !== 'docker'}
                >
                  <option value="">default fault target</option>
                  {CORE_SERVICES.map((svc) => (
                    <option key={svc} value={svc}>
                      {svc}
                    </option>
                  ))}
                </select>
              </div>

              <div className="form-field">
                <label className="form-label" htmlFor="lab-severity">
                  Severity (0.1 - 2.0)
                </label>
                <input
                  id="lab-severity"
                  type="number"
                  step="0.1"
                  min="0.1"
                  max="2.0"
                  className="input-control mono"
                  value={severity}
                  onChange={(e) => setSeverity(e.target.value)}
                  disabled={!approvalKey}
                />
              </div>

              <div className="form-field">
                <label className="form-label" htmlFor="lab-incident-id">
                  Incident ID
                </label>
                <input
                  id="lab-incident-id"
                  type="text"
                  className="input-control mono"
                  value={incidentIdInput}
                  onChange={(e) => setIncidentIdInput(e.target.value)}
                  disabled={!approvalKey}
                />
              </div>

              <div className="form-field full">
                <label className="form-label" htmlFor="lab-incident-desc">
                  Alert Description (no hint passed)
                </label>
                <input
                  id="lab-incident-desc"
                  type="text"
                  className="input-control"
                  value={descriptionInput}
                  onChange={(e) => setDescriptionInput(e.target.value)}
                  disabled={!approvalKey}
                />
              </div>
            </div>

            <div className="btn-row">
              <button
                type="button"
                className="btn btn-danger"
                onClick={handleInject}
                disabled={!approvalKey || !effectiveFault || Boolean(busyAction)}
              >
                <Flame size={14} aria-hidden="true" />
                <span>{busyAction === 'inject' ? 'Injecting...' : 'Inject Fault'}</span>
              </button>

              <button
                type="submit"
                className="btn btn-primary"
                disabled={!approvalKey || Boolean(busyAction) || !incidentIdInput.trim()}
              >
                <Play size={14} aria-hidden="true" />
                <span>{busyAction === 'trigger' ? 'Triggering...' : 'Trigger Incident'}</span>
              </button>

              <button
                type="button"
                className="btn"
                onClick={handleReset}
                disabled={!approvalKey || Boolean(busyAction)}
              >
                <RotateCcw size={14} aria-hidden="true" />
                <span>{busyAction === 'reset' ? 'Resetting...' : 'Reset Lab'}</span>
              </button>
            </div>
          </form>
        </Panel>
      </div>
    </div>
  )
}
