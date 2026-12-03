import { useCallback, useEffect, useState } from 'react'
import { api, postPayload, type Approval } from '../api'
import { ChipEditor } from '../components/ChipEditor'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { ErrorNote, Loading, Pill, Spinner } from '../components/Bits'
import { ChevronIcon } from '../components/Icons'
import { useHub, useHubEvents } from '../context/Hub'
import { CodeMergeCard, CodeProposalCard, GenericApprovalCard, OpportunityCard, SpendProposalCard, TestPlanCard } from '../components/OdysseusCards'
import { approvalSummary } from '../odysseusUtil'
import { cx, safeUrl, str, timeAgo } from '../util'

const HISTORY_STATUSES = ['approved', 'executed', 'rejected', 'failed'] as const

export function ApprovalHistory({ agentId }: { agentId: string }) {
  const [open, setOpen] = useState(false)
  const [history, setHistory] = useState<Approval[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const lists = await Promise.all(HISTORY_STATUSES.map((s) => api.approvals(s)))
      setHistory(
        lists
          .flat()
          .filter((h) => h.agent === agentId)
          .sort((a, b) => b.id - a.id),
      )
      setError(null)
    } catch (e) {
      if ((e as { status?: number }).status !== 401) setError((e as Error).message)
    }
  }, [agentId])

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    if (open) void load()
  }, [open, load])
  useHubEvents((name) => {
    if (open && (name === 'approval' || name === 'resync')) void load()
  })

  return (
    <section className="history">
      <button type="button" className="disclosure" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
        <span className={cx('chev', open && 'chev-open')}>
          <ChevronIcon />
        </span>
        History
      </button>
      {open && (
        <div className="history-list">
          {error && <ErrorNote message={error} onRetry={() => void load()} />}
          {!history && !error && <Loading />}
          {history?.length === 0 && <p className="hint">No decided approvals yet.</p>}
          {history?.map((h) => (
            <HistoryRow key={h.id} a={h} />
          ))}
        </div>
      )}
    </section>
  )
}

function HistoryRow({ a }: { a: Approval }) {
  const isPost = isPostApproval(a)
  const { text } = postPayload(a)
  const url = safeUrl(a.result.url)
  const err = str(a.result.error)
  const tone = a.status === 'rejected' ? 'skipped' : a.status === 'failed' ? 'failed' : 'done'
  return (
    <details className="card history-row">
      <summary>
        <span className="history-title">{a.title || `Approval #${a.id}`}</span>
        <Pill tone={tone}>{a.status}</Pill>
        <span className="hint">{timeAgo(a.decided_at ?? a.created_at)}</span>
      </summary>
      {a.kind === 'code_proposal' || a.kind === 'code_merge' ? (
        <ProposalDetails approval={a} />
      ) : (
        <p className="plain pre">{isPost ? text : approvalSummary(a)}</p>
      )}
      {url && isPost && (
        <a href={url} target="_blank" rel="noopener noreferrer">
          View on LinkedIn
        </a>
      )}
      {err && <p className="form-error">{err}</p>}
    </details>
  )
}

type ApprovalCardProps = {
  approval: Approval
  onUpdated: (a: Approval) => void
  onSettled: (msg: string, id: number) => void
}

/** Only LinkedIn drafts use the post editor. Every other kind has its own card or the generic one. */
function isPostApproval(a: Approval): boolean {
  return a.kind === 'post'
}

export function ApprovalCard(props: ApprovalCardProps & { onSent?: (a: Approval) => void }) {
  const { kind } = props.approval
  if (kind === 'opportunity') return <OpportunityCard {...props} />
  if (kind === 'spend_proposal') return <SpendProposalCard {...props} />
  if (kind === 'test_plan') return <TestPlanCard {...props} />
  if (kind === 'code_proposal') return <CodeProposalCard {...props} />
  if (kind === 'code_merge') return <CodeMergeCard {...props} />
  if (isPostApproval(props.approval)) return <PostApprovalCard {...props} />
  return <GenericApprovalCard {...props} />
}

function ProposalDetails({ approval }: { approval: Approval }) {
  return (
    <>
      {str(approval.payload.why) && <p className="plain pre">{str(approval.payload.why)}</p>}
      {str(approval.payload.change) && <p className="plain pre">{str(approval.payload.change)}</p>}
    </>
  )
}

function PostApprovalCard({
  approval,
  onUpdated,
  onSettled,
}: ApprovalCardProps) {
  const { toast } = useHub()
  const orig = postPayload(approval)
  const withHash = Array.isArray(approval.payload.hashtags) && approval.payload.hashtags.some((t) => String(t).startsWith('#'))
  const strip = (tags: string[]) => tags.map((t) => t.replace(/^#+/, ''))
  const [text, setText] = useState(orig.text)
  const [tags, setTags] = useState(strip(orig.hashtags))
  const [busy, setBusy] = useState<null | 'approve' | 'reject' | 'save' | 'rewrite'>(null)
  const [confirm, setConfirm] = useState(false)
  const [rewriteOpen, setRewriteOpen] = useState(false)
  const [instruction, setInstruction] = useState('')
  const [syncedId, setSyncedId] = useState(approval.id + ':' + approval.payload_hash)

  // adopt server-side changes (e.g. rewrite result, edits from another device)
  const incoming = approval.id + ':' + approval.payload_hash
  if (incoming !== syncedId) {
    setSyncedId(incoming)
    setText(orig.text)
    setTags(strip(orig.hashtags))
  }

  const outTags = () => (withHash ? tags.map((t) => `#${t}`) : tags)
  const payload = () => ({ ...approval.payload, text, hashtags: outTags() })
  const saveEdits = () => api.decide(approval.id, {
    decision: 'edit', payload: payload(), payload_hash: approval.payload_hash,
  })
  const dirty = text !== orig.text || JSON.stringify(strip(orig.hashtags)) !== JSON.stringify(tags)
  const disabled = busy !== null
  const count = text.length

  const run = async (kind: NonNullable<typeof busy>, fn: () => Promise<void>) => {
    setBusy(kind)
    try {
      await fn()
    } catch (e) {
      if ((e as { status?: number }).status !== 401) toast((e as Error).message, 'error')
    } finally {
      setBusy(null)
    }
  }

  const approve = () => {
    setConfirm(false)
    void run('approve', async () => {
      let reviewed = approval
      if (dirty) {
        reviewed = await saveEdits()
        onUpdated(reviewed)
      }
      const r = await api.decide(approval.id, { decision: 'approve', payload_hash: reviewed.payload_hash })
      onSettled(r.status === 'failed' ? 'Publishing failed.' : r.result.dry_run ? 'Approved in dry run.' : 'Published to LinkedIn.', approval.id)
    })
  }
  const reject = () =>
    void run('reject', async () => {
      await api.decide(approval.id, { decision: 'reject' })
      onSettled('Draft rejected.', approval.id)
    })
  const save = () =>
    void run('save', async () => {
      const r = await saveEdits()
      onUpdated(r)
      toast('Edits saved.')
    })
  const rewrite = () =>
    void run('rewrite', async () => {
      const r = await api.decide(approval.id, {
        decision: 'edit', instruction: instruction.trim(), payload_hash: approval.payload_hash,
      })
      onUpdated(r)
      setInstruction('')
      setRewriteOpen(false)
      toast('Draft rewritten.')
    })

  return (
    <article className="card approval" aria-label={approval.title || 'Draft'}>
      <header className="card-head">
        <div>
          <h2>{approval.title || 'Untitled draft'}</h2>
          <p className="hint">
            {approval.agent} · {approval.kind} · {timeAgo(approval.created_at)}
          </p>
        </div>
        <Pill tone="queued">pending</Pill>
      </header>

      <div className="field">
        <label className="label" htmlFor={`t${approval.id}`}>
          Post text
        </label>
        <textarea
          id={`t${approval.id}`}
          className="input post-input"
          value={text}
          disabled={disabled}
          rows={Math.min(16, Math.max(6, text.split('\n').length + 2))}
          onChange={(e) => setText(e.target.value)}
        />
        <p className={cx('hint', 'counter', count > 3000 && 'over')}>{count} / 3000</p>
      </div>

      <ChipEditor label="Hashtags" prefix="#" value={tags} onChange={setTags} placeholder="Add hashtag" />

      {rewriteOpen && (
        <div className="field rewrite">
          <label className="label" htmlFor={`r${approval.id}`}>
            How should it change?
          </label>
          <textarea
            id={`r${approval.id}`}
            className="input"
            rows={2}
            autoFocus
            placeholder="e.g. Shorter, more personal, open with a question"
            value={instruction}
            disabled={disabled}
            onChange={(e) => setInstruction(e.target.value)}
          />
          <div className="row end">
            <button type="button" className="btn" disabled={disabled} onClick={() => setRewriteOpen(false)}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary" disabled={disabled || !instruction.trim()} onClick={rewrite}>
              {busy === 'rewrite' ? (
                <>
                  <Spinner label="Rewriting" /> Rewriting…
                </>
              ) : (
                'Rewrite'
              )}
            </button>
          </div>
        </div>
      )}

      <div className="actions">
        <button type="button" className="btn btn-primary" disabled={disabled || !text.trim()} onClick={() => setConfirm(true)}>
          {busy === 'approve' ? 'Approving…' : 'Approve'}
        </button>
        <button type="button" className="btn btn-danger-outline" disabled={disabled} onClick={reject}>
          {busy === 'reject' ? 'Rejecting…' : 'Reject'}
        </button>
        <button type="button" className="btn" disabled={disabled || !dirty} onClick={save}>
          {busy === 'save' ? 'Saving…' : 'Save edits'}
        </button>
        {!rewriteOpen && (
          <button type="button" className="btn" disabled={disabled} onClick={() => setRewriteOpen(true)}>
            Rewrite…
          </button>
        )}
      </div>

      <ConfirmDialog
        open={confirm}
        title="Publish to LinkedIn now?"
        confirmLabel="Publish"
        onConfirm={approve}
        onCancel={() => setConfirm(false)}
      >
        <p className="hint">This posts the text above publicly from your account.</p>
      </ConfirmDialog>
    </article>
  )
}
