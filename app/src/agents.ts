import type { Agent } from './api'

export type AgentTab = 'brief' | 'chat' | 'activity' | 'settings'
export const TABS: Array<{ id: AgentTab; label: string }> = [
  { id: 'brief', label: 'Brief' },
  { id: 'chat', label: 'Chat' },
  { id: 'activity', label: 'Activity' },
  { id: 'settings', label: 'Settings' },
]

/** Orb palette: [c1, c2, c3, c4], from the approved prototype. Agents that are not live render grey (see Orb). */
export type OrbColors = [string, string, string, string]

export interface AgentDef {
  /** Route id, e.g. #/a/momus/brief */
  id: string
  /** Backend agent id; only set for agents that exist on the hub. */
  backendId?: string
  name: string
  job: string
  description: string
  orb: OrbColors
}

/** Kairos: warm amber, distinct from Momus orange and Pluto ember. */
const AMBER_ORB: OrbColors = ['#b8860b', '#f3d27a', '#fffbea', '#e0b13a']
export const GREY_ORB: OrbColors = ['#8a8a8a', '#cfcfcf', '#ffffff', '#a9a9a9']

export const AGENT_DEFS: AgentDef[] = [
  { id: 'hermes', backendId: 'hermes', name: 'Hermes', job: 'Markets', description: 'Will brief you on your watchlist and the markets each morning.', orb: ['#1f8f5a', '#7be0a6', '#e9fff2', '#36c48a'] },
  { id: 'athena', backendId: 'athena', name: 'Athena', job: 'School', description: 'Will track your deadlines and plan the time to meet them.', orb: ['#4a5bd6', '#a7b4ff', '#ffffff', '#6f86ff'] },
  { id: 'pluto', name: 'Pluto', job: 'Gig alerts', description: 'Will watch your inbox for gig invitations and tell you which are worth it before they close.', orb: ['#a3261c', '#ff9d86', '#fff1ec', '#de4b33'] },
  {
    id: 'momus',
    backendId: 'linkedin',
    name: 'Momus',
    job: 'LinkedIn',
    description: 'Drafts LinkedIn posts for your approval and can read your feed.',
    orb: ['#e0662f', '#ffc08f', '#fff4ea', '#ff8f57'],
  },
  { id: 'artemis', name: 'Artemis', job: 'Jobs', description: 'Will find the 5 best internships for you each morning.', orb: GREY_ORB },
  { id: 'midas', name: 'Midas', job: 'Research', description: 'Will build the research file for your Seeking Alpha article.', orb: GREY_ORB },
  { id: 'odysseus', backendId: 'odysseus', name: 'Odysseus', job: 'Opportunities', description: 'Researches who would buy AI agents in NL and Poland. Never contacts anyone without you.', orb: ['#0f6b6b', '#5fd0c4', '#eafffb', '#2a9d8f'] },
  { id: 'kairos', backendId: 'kairos', name: 'Kairos', job: 'Deals', description: 'Finds the lowest total price for flights, electronics and designer pieces, when you ask.', orb: AMBER_ORB },
]

export interface AgentView extends AgentDef {
  live: boolean
  /** Hub data, only for live agents. */
  data?: Agent
}

/** Joins the static catalogue with the hub's agent list. An agent is live only if the hub reports its backend id. */
export function resolveAgents(hub: Agent[] | null): AgentView[] {
  const views = AGENT_DEFS.map((d) => {
    const data = d.backendId ? hub?.find((a) => a.name === d.backendId) : undefined
    return { ...d, live: !!data, data }
  })
  // DESIGN.md: live agents first, coming-soon agents after (stable within each group).
  return [...views.filter((v) => v.live), ...views.filter((v) => !v.live)]
}

export function agentByBackendId(views: AgentView[], backendId: string): AgentView | undefined {
  return views.find((v) => v.backendId === backendId)
}
export function isTab(t: string | undefined): t is AgentTab {
  return !!t && TABS.some((x) => x.id === t)
}
