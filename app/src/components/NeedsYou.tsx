import type { Approval } from '../api'
import { GREY_ORB, type AgentView } from '../agents'
import { timeAgo } from '../util'
import { Orb } from './Orb'

const KIND_LABEL: Record<string, string> = {
  post: 'Post draft',
  code_proposal: 'Code proposal',
  opportunity: 'Opportunity',
  spend_proposal: 'Spend proposal',
  test_plan: 'Test plan',
  code_merge: 'Code change',
}

function approvalKind(a: Approval): string {
  return KIND_LABEL[a.kind] ?? a.kind.replace(/_/g, ' ')
}

/** Stand-in for an approval whose agent is not in the catalogue. */
function unknownAgent(id: string): AgentView {
  return { id, name: id, job: '', description: '', orb: GREY_ORB, live: false }
}

export function NeedsYouRow({
  approval,
  views,
  action = 'Review',
  expanded,
  onClick,
}: {
  approval: Approval
  views: AgentView[]
  action?: string
  expanded?: boolean
  onClick: () => void
}) {
  const view = views.find((v) => v.backendId === approval.agent) ?? unknownAgent(approval.agent)
  const title = approval.title || 'Untitled draft'
  return (
    <button type="button" className="nrow" aria-expanded={expanded} onClick={onClick}>
      <Orb agent={view} size={32} />
      <div>
        <div className="t">{title}</div>
        <div className="s">
          {view.name} · {approvalKind(approval)} · {timeAgo(approval.created_at)}
        </div>
      </div>
      <span className="pillbtn">{expanded ? 'Close' : action}</span>
    </button>
  )
}

export function SectionTitle({ count, children }: { count?: number; children: string }) {
  return (
    <h2>
      <span className="hd">
        {count !== undefined && <i className="dot" />}
        {children}
      </span>
      {count !== undefined && <span className="num">{count}</span>}
    </h2>
  )
}
