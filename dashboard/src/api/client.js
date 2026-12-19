export const ORCH_API = 'http://127.0.0.1:8002'
export const ORCH_WS = 'ws://127.0.0.1:8002'
export const GATEWAY_API = 'http://127.0.0.1:8001'

function buildHeaders(approvalKey, extra = {}) {
  return {
    ...extra,
    ...(approvalKey ? { 'X-Aegis-Key': approvalKey } : {}),
  }
}

async function requestJson(url, options = {}) {
  const res = await fetch(url, options)
  const text = await res.text()
  let data = null
  try {
    data = text ? JSON.parse(text) : null
  } catch {
    data = null
  }
  if (!res.ok) {
    const err = new Error((data && data.detail) || `HTTP ${res.status}`)
    err.status = res.status
    err.data = data
    throw err
  }
  return data
}

export function fetchIncidents(approvalKey) {
  return requestJson(`${ORCH_API}/incidents`, { headers: buildHeaders(approvalKey) })
}

export function fetchIncident(approvalKey, incidentId) {
  return requestJson(`${ORCH_API}/incidents/${encodeURIComponent(incidentId)}`, {
    headers: buildHeaders(approvalKey),
  })
}

export function fetchLlmCounters(approvalKey) {
  return requestJson(`${ORCH_API}/llm-call-counters`, { headers: buildHeaders(approvalKey) })
}

export function fetchTargetSnapshot(approvalKey) {
  return requestJson(`${ORCH_API}/target/snapshot`, { headers: buildHeaders(approvalKey) })
}

export function fetchAuditLog(approvalKey, limit = 50) {
  return requestJson(`${GATEWAY_API}/audit-log?limit=${limit}`, { headers: buildHeaders(approvalKey) })
}

export function verifyAuditChain(approvalKey) {
  return requestJson(`${GATEWAY_API}/audit-log/verify`, { headers: buildHeaders(approvalKey) })
}

export function injectFault(approvalKey, { faultType, incidentId = 'default', service = '', severity = 1.0 }) {
  const params = new URLSearchParams({ incident_id: incidentId || 'default', severity: String(severity) })
  if (service) params.set('service', service)
  return requestJson(`${ORCH_API}/target/faults/${encodeURIComponent(faultType)}?${params.toString()}`, {
    method: 'POST',
    headers: buildHeaders(approvalKey),
  })
}

export function resetTarget(approvalKey, incidentId = 'default') {
  const params = new URLSearchParams({ incident_id: incidentId || 'default' })
  return requestJson(`${ORCH_API}/target/reset?${params.toString()}`, {
    method: 'POST',
    headers: buildHeaders(approvalKey),
  })
}

export function createIncident(approvalKey, payload) {
  return requestJson(`${ORCH_API}/incidents`, {
    method: 'POST',
    headers: buildHeaders(approvalKey, { 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  })
}

export function confirmIncident(approvalKey, incidentId) {
  return requestJson(`${ORCH_API}/incidents/${encodeURIComponent(incidentId)}/confirm`, {
    method: 'POST',
    headers: buildHeaders(approvalKey),
  })
}

export function rejectIncident(approvalKey, incidentId) {
  return requestJson(`${ORCH_API}/incidents/${encodeURIComponent(incidentId)}/reject`, {
    method: 'POST',
    headers: buildHeaders(approvalKey),
  })
}
