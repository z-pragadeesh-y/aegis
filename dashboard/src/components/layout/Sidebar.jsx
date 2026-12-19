import { Activity, GitBranch, LayoutDashboard, Shield, ShieldCheck } from 'lucide-react'

const NAV_ITEMS = [
  { id: 'overview', label: 'Overview', Icon: LayoutDashboard },
  { id: 'incidents', label: 'Incidents', Icon: Activity },
  { id: 'topology', label: 'Topology', Icon: GitBranch },
  { id: 'audit', label: 'Audit & Security', Icon: ShieldCheck },
]

export function Sidebar({ activeTab, onSelectTab, pendingApprovalsCount }) {
  return (
    <aside className="sidebar" aria-label="Primary navigation">
      <div className="brand-block">
        <span className="brand-mark" aria-hidden="true">
          <Shield size={16} />
        </span>
        <div>
          <div className="brand-title">AEGIS</div>
          <div className="brand-sub">SRE Swarm Console</div>
        </div>
      </div>

      <nav className="nav-list" aria-label="Console sections">
        {NAV_ITEMS.map(({ id, label, Icon }) => {
          const isActive = activeTab === id
          return (
            <button
              key={id}
              type="button"
              className={`nav-btn ${isActive ? 'active' : ''}`}
              aria-current={isActive ? 'page' : undefined}
              onClick={() => onSelectTab(id)}
            >
              <span className="nav-btn-left">
                <Icon size={15} aria-hidden="true" />
                <span>{label}</span>
              </span>
              {id === 'incidents' && pendingApprovalsCount > 0 ? (
                <span className="nav-count" aria-label={`${pendingApprovalsCount} pending approvals`}>
                  {pendingApprovalsCount}
                </span>
              ) : null}
            </button>
          )
        })}
      </nav>

      <div className="sidebar-footer">
        <span>Operator control plane</span>
        <span style={{ fontFamily: 'var(--font-mono)' }}>127.0.0.1:8001 / 8002</span>
      </div>
    </aside>
  )
}
