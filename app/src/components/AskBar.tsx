import { useNavigate } from 'react-router-dom'
import { SendIcon } from './Icons'

/** Fixed pill at the bottom of Today and Brief; opens the agent's chat. */
export function AskBar({ agentId, name }: { agentId: string; name: string }) {
  const navigate = useNavigate()
  return (
    <button type="button" className="askbar" aria-label={`Ask ${name}`} onClick={() => navigate(`/a/${agentId}/chat`)}>
      <span>Ask {name}</span>
      <i className="send">
        <SendIcon />
      </i>
    </button>
  )
}
