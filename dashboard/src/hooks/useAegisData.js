import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  confirmIncident,
  createIncident,
  fetchAuditLog,
  fetchIncident,
  fetchIncidents,
  fetchLlmCounters,
  fetchTargetSnapshot,
  injectFault,
  ORCH_WS,
  rejectIncident,
  resetTarget,
  verifyAuditChain,
} from '../api/client'

export function useAegisData() {
  const [approvalKey, setApprovalKeyRaw] = useState('')
  const [incidents, setIncidents] = useState([])
  const [selectedId, setSelectedId] = useState('')
  const [incidentState, setIncidentState] = useState(null)
  const [targetData, setTargetData] = useState(null)
  const [llmCounters, setLlmCounters] = useState(null)
  const [auditLogs, setAuditLogs] = useState([])
  const [auditVerify, setAuditVerify] = useState(null)

  const [apiStatus, setApiStatus] = useState('idle') // idle | ok | unauthorized | unreachable
  const [apiError, setApiError] = useState('')
  const [globalWsStatus, setGlobalWsStatus] = useState('idle') // idle | connected | reconnecting | closed
  const [incidentWsStatus, setIncidentWsStatus] = useState('idle')
  const [nowMs, setNowMs] = useState(() => Date.now())

  const selectedIdRef = useRef(selectedId)
  useEffect(() => {
    selectedIdRef.current = selectedId
  }, [selectedId])

  const setApprovalKey = useCallback((nextVal) => {
    setApprovalKeyRaw(nextVal)
    if (!nextVal) {
      setIncidents([])
      setSelectedId('')
      setIncidentState(null)
      setTargetData(null)
      setLlmCounters(null)
      setAuditLogs([])
      setAuditVerify(null)
      setApiStatus('idle')
      setApiError('')
      setGlobalWsStatus('idle')
      setIncidentWsStatus('idle')
    }
  }, [])

  const refreshAll = useCallback(async (keyOverride) => {
    const k = keyOverride !== undefined ? keyOverride : approvalKey
    if (!k) return
    try {
      const [incList, counters, snap] = await Promise.all([
        fetchIncidents(k),
        fetchLlmCounters(k),
        fetchTargetSnapshot(k),
      ])
      setIncidents(Array.isArray(incList) ? incList : [])
      if (Array.isArray(incList) && incList.length > 0) {
        setSelectedId((prev) => prev || incList[incList.length - 1].incident_id)
      }
      setLlmCounters(counters)
      setTargetData(snap)
      setApiStatus('ok')
      setApiError('')
    } catch (err) {
      if (err.status === 401) {
        setApiStatus('unauthorized')
        setApiError('Invalid X-Aegis-Key rejected by Orchestrator (401).')
      } else {
        setApiStatus('unreachable')
        setApiError(err.message || 'Orchestrator unreachable')
      }
    }
  }, [approvalKey])

  const refreshAudit = useCallback(async () => {
    if (!approvalKey) return
    try {
      const [logs, verify] = await Promise.all([
        fetchAuditLog(approvalKey, 60),
        verifyAuditChain(approvalKey),
      ])
      setAuditLogs(Array.isArray(logs) ? logs : [])
      setAuditVerify(verify)
    } catch (err) {
      setApiError(err.status === 401 ? 'Gateway rejected X-Aegis-Key (401).' : (err.message || 'Policy Gateway unreachable'))
    }
  }, [approvalKey])

  // Periodic API polling + reconnect when key is present
  useEffect(() => {
    if (!approvalKey) return undefined
    let active = true
    const run = async () => {
      if (!active) return
      await refreshAll()
      await refreshAudit()
    }
    const initTimer = setTimeout(run, 0)
    const pollTimer = setInterval(run, 4000)
    return () => {
      active = false
      clearTimeout(initTimer)
      clearInterval(pollTimer)
    }
  }, [approvalKey, refreshAll, refreshAudit])

  // Global WebSocket for incident list
  useEffect(() => {
    if (!approvalKey) return undefined
    let ws = null
    let timer = null
    let cancelled = false

    const connect = () => {
      if (cancelled) return
      ws = new WebSocket(`${ORCH_WS}/ws/incidents`)
      ws.onopen = () => {
        ws.send(JSON.stringify({ x_aegis_key: approvalKey }))
        setGlobalWsStatus('connected')
      }
      ws.onmessage = (evt) => {
        try {
          const msg = JSON.parse(evt.data)
          if (msg.event_type === 'init') {
            const list = Array.isArray(msg.incidents) ? msg.incidents : []
            setIncidents(list)
            if (list.length > 0) {
              setSelectedId((prev) => prev || list[list.length - 1].incident_id)
            }
          } else if (msg.event_type === 'incident_updated') {
            setIncidents((prev) => {
              const idx = prev.findIndex((i) => i.incident_id === msg.incident_id)
              if (idx >= 0) {
                const copy = [...prev]
                copy[idx] = { ...copy[idx], status: msg.status, updated_at: msg.updated_at }
                return copy
              }
              return [
                ...prev,
                {
                  incident_id: msg.incident_id,
                  description: msg.description,
                  status: msg.status,
                  updated_at: msg.updated_at,
                },
              ]
            })
          }
        } catch (err) {
          console.warn('Global WS parse failed:', err)
        }
      }
      ws.onclose = () => {
        if (!cancelled) {
          setGlobalWsStatus('reconnecting')
          timer = setTimeout(connect, 2000)
        } else {
          setGlobalWsStatus('closed')
        }
      }
      ws.onerror = () => {
        if (!cancelled) setGlobalWsStatus('reconnecting')
      }
    }

    connect()
    return () => {
      cancelled = true
      if (ws) ws.close()
      if (timer) clearTimeout(timer)
    }
  }, [approvalKey])

  // Per-incident fetch + WebSocket subscription
  useEffect(() => {
    if (!approvalKey || !selectedId) return undefined
    let ws = null
    let timer = null
    let cancelled = false

    const loadDetail = async () => {
      try {
        const data = await fetchIncident(approvalKey, selectedId)
        if (!cancelled) setIncidentState(data)
      } catch {
        // handled by API banner
      }
    }
    const initFetch = setTimeout(loadDetail, 0)

    const connectIncident = () => {
      if (cancelled) return
      ws = new WebSocket(`${ORCH_WS}/ws/incidents/${encodeURIComponent(selectedId)}`)
      ws.onopen = () => {
        ws.send(JSON.stringify({ x_aegis_key: approvalKey }))
        setIncidentWsStatus('connected')
      }
      ws.onmessage = (evt) => {
        try {
          const msg = JSON.parse(evt.data)
          if (msg.state && msg.state.incident_id === selectedIdRef.current) {
            setIncidentState(msg.state)
            setIncidents((prev) => {
              const idx = prev.findIndex((i) => i.incident_id === msg.state.incident_id)
              if (idx < 0) return [...prev, msg.state]
              const copy = [...prev]
              copy[idx] = msg.state
              return copy
            })
          }
        } catch (err) {
          console.warn('Incident WS parse failed:', err)
        }
      }
      ws.onclose = () => {
        if (!cancelled) {
          setIncidentWsStatus('reconnecting')
          timer = setTimeout(connectIncident, 2000)
        } else {
          setIncidentWsStatus('closed')
        }
      }
      ws.onerror = () => {
        if (!cancelled) setIncidentWsStatus('reconnecting')
      }
    }

    connectIncident()
    return () => {
      cancelled = true
      clearTimeout(initFetch)
      if (ws) ws.close()
      if (timer) clearTimeout(timer)
    }
  }, [approvalKey, selectedId])

  const hasPendingApprovals = useMemo(
    () => incidents.some((i) => i.status === 'awaiting_approval'),
    [incidents],
  )

  useEffect(() => {
    if (!hasPendingApprovals) return undefined
    const t = setInterval(() => setNowMs(Date.now()), 1000)
    return () => clearInterval(t)
  }, [hasPendingApprovals])

  const activeIncidentState = selectedId ? incidentState : null

  const runInjectFault = useCallback(async (opts) => {
    const res = await injectFault(approvalKey, opts)
    await refreshAll()
    return res
  }, [approvalKey, refreshAll])

  const runResetLab = useCallback(async (incidentId = 'default') => {
    const res = await resetTarget(approvalKey, incidentId)
    await refreshAll()
    return res
  }, [approvalKey, refreshAll])

  const runCreateIncident = useCallback(async (payload) => {
    const created = await createIncident(approvalKey, payload)
    setSelectedId(created.incident_id)
    setIncidentState(created)
    await refreshAll()
    return created
  }, [approvalKey, refreshAll])

  const runConfirm = useCallback(async (incidentId) => {
    const data = await confirmIncident(approvalKey, incidentId)
    if (selectedIdRef.current === incidentId) setIncidentState(data)
    await Promise.all([refreshAll(), refreshAudit()])
    return data
  }, [approvalKey, refreshAll, refreshAudit])

  const runReject = useCallback(async (incidentId) => {
    const data = await rejectIncident(approvalKey, incidentId)
    if (selectedIdRef.current === incidentId) setIncidentState(data)
    await Promise.all([refreshAll(), refreshAudit()])
    return data
  }, [approvalKey, refreshAll, refreshAudit])

  return {
    approvalKey,
    setApprovalKey,
    incidents,
    selectedId,
    setSelectedId,
    incidentState: activeIncidentState,
    targetData,
    llmCounters,
    auditLogs,
    auditVerify,
    apiStatus,
    apiError,
    globalWsStatus,
    incidentWsStatus,
    nowMs,
    refreshAll,
    refreshAudit,
    runInjectFault,
    runResetLab,
    runCreateIncident,
    runConfirm,
    runReject,
  }
}
