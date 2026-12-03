import type { CSSProperties } from 'react'
import { GREY_ORB, type AgentView } from '../agents'
import { cx } from '../util'

/** Agent identity: a soft, slowly turning gradient. Grey and still when the agent is not live yet. */
export function Orb({ agent, size, working }: { agent: AgentView; size?: number; working?: boolean }) {
  const c = agent.live ? agent.orb : GREY_ORB
  const style = { '--c1': c[0], '--c2': c[1], '--c3': c[2], '--c4': c[3], ...(size ? { '--s': `${size}px` } : {}) } as CSSProperties
  return <i className={cx('orb', !agent.live && 'soon', agent.live && !working && 'idle')} style={style} aria-hidden="true" />
}
