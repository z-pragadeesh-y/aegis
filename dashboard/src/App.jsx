import { useMemo, useState } from 'react'
import { AlertTriangle, RefreshCw, WifiOff } from 'lucide-react'
import { useAegisData } from './hooks/useAegisData'
import { Sidebar } from './components/layout/Sidebar'
import { TopBar } from './components/layout/TopBar'
import { NoticeBanner } from './components/ui/Primitives'
import { OverviewScreen } from './components/screens/OverviewScreen'
import { IncidentsScreen } from './components/screens/IncidentsScreen'
import { TopologyScreen } from './components/screens/TopologyScreen'
import { AuditScreen } from './components/screens/AuditScreen'

export function App() {
  const [activeTab, setActiveTab] = useState('overview')
  const aegis = useAegisData()

  const pendingCount = useMemo(
    () => aegis.incidents.filter((i) => i.status === 'awaiting_approval').length,
    [aegis.incidents],
  )

  const handleSelectIncident = (incidentId) => {
    aegis.setSelectedId(incidentId)
    setActiveTab('incidents')
  }

  return (
    <div className="app-shell">
      <Sidebar
        activeTab={activeTab}
        onSelectTab={setActiveTab}
        pendingApprovalsCount={pendingCount}
      />

      <div className="main-area">
        <TopBar
          activeTab={activeTab}
          targetMode={aegis.targetData?.target_mode || ''}
          apiStatus={aegis.apiStatus}
          globalWsStatus={aegis.globalWsStatus}
          approvalKey={aegis.approvalKey}
          onChangeKey={aegis.setApprovalKey}
        />

        <main className="page-content">
          {aegis.apiError ? (
            <NoticeBanner
              tone="red"
              icon={AlertTriangle}
              message={aegis.apiError}
              action={
                <button type="button" className="btn" onClick={() => aegis.refreshAll()}>
                  <RefreshCw size={13} aria-hidden="true" />
                  <span>Retry</span>
                </button>
              }
            />
          ) : null}

          {aegis.approvalKey && aegis.globalWsStatus === 'reconnecting' ? (
            <NoticeBanner
              tone="amber"
              icon={WifiOff}
              message="Live updates were interrupted. Reconnecting automatically."
            />
          ) : null}

          {activeTab === 'overview' ? (
            <OverviewScreen
              approvalKey={aegis.approvalKey}
              incidents={aegis.incidents}
              targetData={aegis.targetData}
              llmCounters={aegis.llmCounters}
              nowMs={aegis.nowMs}
              onSelectIncident={handleSelectIncident}
              onInjectFault={aegis.runInjectFault}
              onResetLab={aegis.runResetLab}
              onCreateIncident={aegis.runCreateIncident}
            />
          ) : null}

          {activeTab === 'incidents' ? (
            <IncidentsScreen
              approvalKey={aegis.approvalKey}
              incidents={aegis.incidents}
              selectedId={aegis.selectedId}
              incidentState={aegis.incidentState}
              nowMs={aegis.nowMs}
              onSelectIncident={aegis.setSelectedId}
              onConfirm={aegis.runConfirm}
              onReject={aegis.runReject}
            />
          ) : null}

          {activeTab === 'topology' ? (
            <TopologyScreen
              approvalKey={aegis.approvalKey}
              targetData={aegis.targetData}
              incidentState={aegis.incidentState}
            />
          ) : null}

          {activeTab === 'audit' ? (
            <AuditScreen
              approvalKey={aegis.approvalKey}
              auditLogs={aegis.auditLogs}
              auditVerify={aegis.auditVerify}
              onRefreshAudit={aegis.refreshAudit}
              apiStatus={aegis.apiStatus}
              incidents={aegis.incidents}
            />
          ) : null}
        </main>
      </div>
    </div>
  )
}

export default App
