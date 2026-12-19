import { CheckCircle2, Cpu, KeyRound, Radio, WifiOff, XCircle } from 'lucide-react'

const TAB_TITLES = {
  overview: 'System Overview',
  incidents: 'Incident Investigation',
  topology: 'Service Topology',
  audit: 'Audit & Security',
}

export function TopBar({
  activeTab,
  targetMode,
  apiStatus,
  globalWsStatus,
  approvalKey,
  onChangeKey,
}) {
  const apiTone = apiStatus === 'ok' ? 'green' : apiStatus === 'idle' ? 'neutral' : 'red'
  const apiLabel =
    apiStatus === 'ok'
      ? 'API Connected'
      : apiStatus === 'unauthorized'
        ? 'API Auth Failed (401)'
        : apiStatus === 'unreachable'
          ? 'API Unreachable'
          : 'API Key Needed'

  const wsTone = globalWsStatus === 'connected' ? 'green' : globalWsStatus === 'reconnecting' ? 'amber' : 'neutral'
  const wsLabel =
    globalWsStatus === 'connected'
      ? 'WS Live'
      : globalWsStatus === 'reconnecting'
        ? 'WS Reconnecting'
        : 'WS Idle'

  const ApiIcon = apiStatus === 'ok' ? CheckCircle2 : XCircle
  const WsIcon = globalWsStatus === 'connected' ? Radio : WifiOff

  return (
    <header className="topbar">
      <div className="topbar-left">
        <h1 className="topbar-title">{TAB_TITLES[activeTab] || 'Aegis'}</h1>
        <span className={`status-badge tone-${targetMode ? 'cyan' : 'neutral'}`}>
          <Cpu size={12} aria-hidden="true" />
          <span>Target: {targetMode || '—'}</span>
        </span>
      </div>

      <div className="topbar-right">
        <span className={`status-badge tone-${wsTone}`} aria-live="polite">
          <WsIcon size={12} aria-hidden="true" />
          <span>{wsLabel}</span>
        </span>

        <span className={`status-badge tone-${apiTone}`} aria-live="polite">
          <ApiIcon size={12} aria-hidden="true" />
          <span>{apiLabel}</span>
        </span>

        <div className="key-control">
          <KeyRound size={13} aria-hidden="true" style={{ color: 'var(--text-muted)' }} />
          <label htmlFor="aegis-operator-key">Key</label>
          <input
            id="aegis-operator-key"
            type="password"
            className="key-input"
            placeholder="AEGIS_APPROVAL_KEY"
            value={approvalKey}
            onChange={(e) => onChangeKey(e.target.value)}
            autoComplete="off"
            aria-label="Operator approval key"
          />
          {approvalKey ? (
            <button
              type="button"
              className="key-clear-btn"
              onClick={() => onChangeKey('')}
              aria-label="Clear approval key from memory"
            >
              Clear
            </button>
          ) : null}
        </div>
      </div>
    </header>
  )
}
