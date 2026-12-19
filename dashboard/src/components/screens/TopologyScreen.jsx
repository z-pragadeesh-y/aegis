import { useState } from 'react'
import { AlertTriangle, GitBranch, Info, Server } from 'lucide-react'
import { EmptyState, NoticeBanner, Panel, StatusBadge } from '../ui/Primitives'

const NODE_POSITIONS = {
  web: { x: 80, y: 120 },
  orders: { x: 310, y: 120 },
  store: { x: 540, y: 120 },
}

const NODE_W = 170
const NODE_H = 88

function classifyNodeHealth(s) {
  if (!s) return 'unknown'
  if (s.state && s.state !== 'running') return 'unhealthy'
  if (s.oom_killed || s.network_connected === false || s.health_ok === false) return 'unhealthy'
  if ((s.error_rate || 0) >= 0.25 || (s.health_latency_ms || 0) >= 250) return 'degraded'
  if ((s.cpu_percent || 0) >= 75 || (s.error_rate || 0) > 0) return 'degraded'
  return 'healthy'
}

function edgeStatus(fromSvc, toSvc, servicesMap) {
  if (!servicesMap) return { failing: false, label: 'HTTP' }
  const src = servicesMap[fromSvc]
  const dst = servicesMap[toSvc]
  const dstHealth = classifyNodeHealth(dst)
  const srcLogs = (src?.recent_log_lines || []).join(' ').toLowerCase()
  const mentionsTargetFail =
    srcLogs.includes(`${toSvc} upstream`) ||
    srcLogs.includes(`upstream ${toSvc}`) ||
    srcLogs.includes(`timed out`)
  const failing = dstHealth !== 'healthy' || mentionsTargetFail
  return {
    failing,
    label: failing ? `${toSvc} error / unreachable` : 'HTTP OK',
  }
}

export function TopologyScreen({ approvalKey, targetData, incidentState }) {
  const [selectedNode, setSelectedNode] = useState('orders')
  const topology = targetData?.topology || null
  const snapshot = targetData?.snapshot || null
  const servicesMap = snapshot?.services || null
  const rootCauseService = incidentState?.diagnosis?.root_cause_service || null
  const targetMode = targetData?.target_mode || ''

  const servicesList = topology?.services || ['web', 'orders', 'store']
  const deps = topology?.dependencies || { web: ['orders'], orders: ['store'], store: [] }

  const edges = []
  for (const src of servicesList) {
    for (const dst of deps[src] || []) {
      if (NODE_POSITIONS[src] && NODE_POSITIONS[dst]) {
        edges.push({ src, dst, ...edgeStatus(src, dst, servicesMap) })
      }
    }
  }

  const activeSvcData = servicesMap ? servicesMap[selectedNode] : null
  const activeSvcHealth = classifyNodeHealth(activeSvcData)

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--sp-3)' }}>
      {targetMode === 'sim' ? (
        <NoticeBanner
          tone="cyan"
          icon={Info}
          message="Target mode is 'sim' (aggregate metrics only). Switch AEGIS_TARGET=docker for live container-level node metrics."
        />
      ) : null}

      <div className="topology-layout">
        <Panel
          title={
            <>
              <GitBranch size={14} aria-hidden="true" />
              <span>Service Dependency Graph ({topology?.call_chain || 'web -> orders -> store'})</span>
            </>
          }
          meta={rootCauseService ? `Root ring: ${rootCauseService}` : 'Click node to inspect'}
        >
          {!approvalKey ? (
            <EmptyState message="Enter the operator X-Aegis-Key to view live service topology." />
          ) : (
            <div className="topology-canvas-wrap">
              <svg
                viewBox="0 0 780 260"
                className="topology-svg"
                role="img"
                aria-label="Service dependency topology from web to orders to store"
              >
                <defs>
                  <marker id="arrow-ok" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
                    <path d="M0,1 L7,4 L0,7 z" fill="#475569" />
                  </marker>
                  <marker id="arrow-fail" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
                    <path d="M0,1 L7,4 L0,7 z" fill="#ef4444" />
                  </marker>
                </defs>

                {/* Dependency edges */}
                {edges.map(({ src, dst, failing, label }) => {
                  const p1 = NODE_POSITIONS[src]
                  const p2 = NODE_POSITIONS[dst]
                  const x1 = p1.x + NODE_W
                  const y1 = p1.y
                  const x2 = p2.x - 4
                  const y2 = p2.y
                  const midX = (x1 + x2) / 2
                  return (
                    <g key={`${src}->${dst}`}>
                      <line
                        x1={x1}
                        y1={y1}
                        x2={x2}
                        y2={y2}
                        stroke={failing ? '#ef4444' : '#475569'}
                        strokeWidth={failing ? 3 : 2}
                        strokeDasharray={failing ? '6 4' : undefined}
                        markerEnd={failing ? 'url(#arrow-fail)' : 'url(#arrow-ok)'}
                      />
                      <text
                        x={midX}
                        y={y1 - 12}
                        textAnchor="middle"
                        fontSize="10"
                        fontFamily="ui-monospace, Consolas, monospace"
                        fill={failing ? '#fca5a5' : '#70829d'}
                      >
                        {label}
                      </text>
                    </g>
                  )
                })}

                {/* Service nodes */}
                {servicesList.map((svcName) => {
                  const pos = NODE_POSITIONS[svcName]
                  if (!pos) return null
                  const sData = servicesMap ? servicesMap[svcName] : null
                  const health = servicesMap ? classifyNodeHealth(sData) : 'unknown'
                  const isUnhealthy = health === 'unhealthy'
                  const isSelected = selectedNode === svcName
                  const isRootCause = rootCauseService === svcName

                  const strokeColor =
                    health === 'healthy'
                      ? '#10b981'
                      : health === 'degraded'
                        ? '#f59e0b'
                        : health === 'unhealthy'
                          ? '#ef4444'
                          : '#475569'
                  const fillColor =
                    health === 'healthy'
                      ? '#0c1f1a'
                      : health === 'degraded'
                        ? '#21180b'
                        : health === 'unhealthy'
                          ? '#261014'
                          : '#131b2a'
                  const statusSymbol = health === 'healthy' ? 'OK' : health === 'degraded' ? 'WARN' : health === 'unhealthy' ? 'DOWN' : 'N/A'

                  const boxX = pos.x
                  const boxY = pos.y - NODE_H / 2

                  return (
                    <g
                      key={svcName}
                      className="svg-node"
                      role="button"
                      tabIndex={0}
                      aria-label={`Inspect ${svcName} service (${health})`}
                      onClick={() => setSelectedNode(svcName)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault()
                          setSelectedNode(svcName)
                        }
                      }}
                    >
                      {isRootCause ? (
                        <rect
                          x={boxX - 7}
                          y={boxY - 7}
                          width={NODE_W + 14}
                          height={NODE_H + 14}
                          rx="11"
                          fill="none"
                          stroke="#22d3ee"
                          strokeWidth="2.5"
                        />
                      ) : null}

                      <rect
                        x={boxX}
                        y={boxY}
                        width={NODE_W}
                        height={NODE_H}
                        rx="7"
                        fill={fillColor}
                        stroke={isSelected ? '#22d3ee' : strokeColor}
                        strokeWidth={isSelected ? 2.5 : 1.75}
                        className={isUnhealthy ? 'svg-pulse' : undefined}
                      />

                      <text
                        x={boxX + 14}
                        y={boxY + 26}
                        fontSize="14"
                        fontWeight="700"
                        fontFamily="ui-monospace, Consolas, monospace"
                        fill="#eef2f7"
                      >
                        {svcName}
                      </text>

                      <text
                        x={boxX + NODE_W - 14}
                        y={boxY + 26}
                        textAnchor="end"
                        fontSize="11"
                        fontWeight="700"
                        fontFamily="ui-monospace, Consolas, monospace"
                        fill={strokeColor}
                      >
                        [{statusSymbol}]
                      </text>

                      <text
                        x={boxX + 14}
                        y={boxY + 48}
                        fontSize="11"
                        fontFamily="ui-monospace, Consolas, monospace"
                        fill="#a8b6cb"
                      >
                        {sData
                          ? `err: ${(Number(sData.error_rate || 0) * 100).toFixed(1)}% · cpu: ${sData.cpu_percent ?? 0}%`
                          : 'no per-node telemetry'}
                      </text>

                      <text
                        x={boxX + 14}
                        y={boxY + 68}
                        fontSize="11"
                        fontFamily="ui-monospace, Consolas, monospace"
                        fill="#70829d"
                      >
                        {isRootCause
                          ? 'ROOT CAUSE SELECTED'
                          : sData
                            ? `state: ${sData.state || '—'} · ${sData.image_version || '—'}`
                            : 'click for details'}
                      </text>
                    </g>
                  )
                })}
              </svg>
            </div>
          )}
        </Panel>

        {/* Node Detail Inspector */}
        <Panel
          title={
            <>
              <Server size={14} aria-hidden="true" />
              <span>Node Details: {selectedNode}</span>
            </>
          }
          actions={servicesMap ? <StatusBadge status={activeSvcHealth} /> : null}
        >
          {!approvalKey ? (
            <EmptyState message="Enter key to inspect live node metrics and logs." />
          ) : !activeSvcData ? (
            <EmptyState
              icon={AlertTriangle}
              message={`No per-service telemetry for '${selectedNode}' in current snapshot (mode=${targetMode || 'unknown'}).`}
            />
          ) : (
            <>
              <div className="kv-grid">
                <div className="kv-item">
                  <span className="kv-label">Container State</span>
                  <span className="kv-val">
                    {activeSvcData.state} (network: {activeSvcData.network_connected ? 'connected' : 'disconnected'})
                  </span>
                </div>
                <div className="kv-item">
                  <span className="kv-label">Version / Restarts</span>
                  <span className="kv-val">
                    {activeSvcData.image_version || '—'} · {activeSvcData.restart_count ?? 0} restarts
                  </span>
                </div>
                <div className="kv-item">
                  <span className="kv-label">CPU / Memory</span>
                  <span className="kv-val">
                    {activeSvcData.cpu_percent}% (cap {activeSvcData.cpu_cap}) · {activeSvcData.memory_percent}%
                  </span>
                </div>
                <div className="kv-item">
                  <span className="kv-label">Health / Latency / OOM</span>
                  <span className="kv-val">
                    {activeSvcData.health_ok ? 'OK' : 'FAIL'} · {activeSvcData.health_latency_ms ?? '—'}ms · OOM:{' '}
                    {activeSvcData.oom_killed ? 'YES' : 'no'}
                  </span>
                </div>
              </div>

              <div>
                <div className="form-label" style={{ marginBottom: '6px' }}>
                  Recent Sanitized Logs ({(activeSvcData.recent_log_lines || []).length})
                </div>
                {(activeSvcData.recent_log_lines || []).length === 0 ? (
                  <EmptyState message="No recent log lines for this service." />
                ) : (
                  <div className="log-box">
                    {(activeSvcData.recent_log_lines || []).map((ln, idx) => (
                      <div key={idx}>{String(ln)}</div>
                    ))}
                  </div>
                )}
              </div>
            </>
          )}
        </Panel>
      </div>
    </div>
  )
}
