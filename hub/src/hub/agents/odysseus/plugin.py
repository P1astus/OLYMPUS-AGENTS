"""Odysseus scheduling, research chat, and proposal approvals."""

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC
from decimal import Decimal

from agents.strict_schema import ensure_strict_json_schema
from pydantic import BaseModel
from sqlalchemy import func
from sqlmodel import Session

from hub.config import get_settings
from hub.core import codex_runner
from hub.core.codex_runner import run_codex
from hub.core.db import Action, Approval, ApprovalStatus, ChatMessage, begin_immediate, select, session
from hub.core.notify import notifier
from hub.core.plugin import Plugin, ScheduledJob

from . import constitution, experiments, ideas, metrics, opportunities, scout
from .builder import Builder
from .night import render_list, run_night, source_link
from .runs import RunPaused, RunTracker, recover_interrupted_runs
from .strategy import active_lessons, prompt_data, prompt_prefix, strategy_values
from .review import CodeProposal, run_review
from .settings import WEEKDAYS, OdysseusSettings, load_settings
from .store import (
    MAX_OPEN_QUESTIONS, OdysseusExperience, OdysseusFinding, OdysseusIdea,
    OdysseusMilestone, OdysseusMoney, OdysseusRun, ResearchMode, load_playbook, question_key, save_version,
)

log = logging.getLogger(__name__)

_MONEY_ENTRY = re.compile(
    r"(?:earned|spent)\s+€?\s*(?P<amount>[0-9]+(?:[.,][0-9]{1,2})?)"
    r"\s*(?:eur\s+|\s+)(?:(?:from|on)\s+)?idea\s+#?(?P<idea>[0-9]+)(?:\s+(?P<note>.*))?",
    re.IGNORECASE | re.DOTALL,
)
_MILESTONE_ENTRY = re.compile(r"milestone\s+idea\s+#?(?P<idea>[0-9]+)\s+(?P<details>.+)", re.IGNORECASE | re.DOTALL)


class ChatReply(BaseModel):
    text: str
    finding_ids: list[int]


class OdysseusBusy(Exception):
    pass


class OdysseusPlugin(Plugin):
    name = "odysseus"
    title = "Odysseus"
    job = "Opportunities"
    tagline = "Researches and tests ways to earn in the Netherlands and Poland."
    settings_schema = OdysseusSettings
    record_only_approvals = frozenset({"opportunity", "spend_proposal", "test_plan", "code_proposal", "code_merge"})

    def __init__(self) -> None:
        self._job_lock = asyncio.Lock()
        self._chat_lock = asyncio.Lock()
        self.builder = Builder()

    def scheduled_jobs(self) -> list[ScheduledJob]:
        settings = load_settings()
        hour, minute = map(int, settings.night_time.split(":"))
        review_day = settings.review_day
        if hour == 23:
            review_day = WEEKDAYS[(WEEKDAYS.index(review_day) + 1) % len(WEEKDAYS)]
        return [
            ScheduledJob("night", self.run_night, at_times=[settings.night_time], days="daily"),
            ScheduledJob("review", self.run_review, at_times=[f"{(hour + 1) % 24:02}:{minute:02}"], days=review_day),
            ScheduledJob("scout", self.run_scout, at_times=settings.scout_times, days="daily"),
        ]

    async def startup(self) -> None:
        recover_interrupted_runs()
        await self.builder.recover_interrupted()

    async def run_night(self) -> None:
        mode = "deep" if constitution.DEEP_SCHEDULE == "night_only" else "normal"
        await self._run_job(mode, self._research, night=True)

    async def run_scout(self) -> None:
        await self._run_job("normal", self._research)

    async def run_review(self) -> None:
        await self._run_job("normal", run_review)

    async def _research(self, settings: OdysseusSettings, *, tracker: RunTracker, night: bool = False) -> None:
        async def scout_after_research(settings: OdysseusSettings, findings: list[dict]) -> None:
            await scout.run_scout(settings, night=night, tracker=tracker, market_findings=findings)

        await run_night(settings, scout_after_research=scout_after_research, tracker=tracker)

    async def _run_job(
        self, mode: ResearchMode, run: Callable[..., Awaitable[object]], **kwargs,
    ) -> None:
        async with self._job_lock:
            tracker = RunTracker(mode, "schedule")
            await self._execute_run(tracker, run, **kwargs)
            if mode == "deep" and kwargs.get("night"):
                await self.builder.nightly(tracker.id)

    async def _execute_run(
        self, tracker: RunTracker, run: Callable[..., Awaitable[object]], **kwargs,
    ) -> None:
        try:
            tracker.step("Checking Codex usage before starting")
            settings = load_settings()
            await tracker.check_usage(settings)
            await run(settings, tracker=tracker, **kwargs)
        except RunPaused as exc:
            tracker.finish("paused", str(exc))
        except codex_runner.CodexUsageLimitError:
            tracker.finish("paused", "Codex usage limit reached.")
        except asyncio.CancelledError:
            tracker.finish("failed", "The run was interrupted.")
            raise
        except Exception:
            tracker.finish("failed", "Odysseus hit an error. See the hub logs for details.")
            raise
        else:
            tracker.finish("done")

    async def start_manual(self, mode: ResearchMode, *, bus=notifier) -> tuple[int, asyncio.Task]:
        if self._job_lock.locked():
            raise OdysseusBusy
        try:
            # A scheduled waiter can own the next turn just after the lock is released.
            async with asyncio.timeout(0):
                await self._job_lock.acquire()
        except TimeoutError:
            raise OdysseusBusy from None
        try:
            tracker = RunTracker(mode, "manual", bus=bus)
        except BaseException:
            self._job_lock.release()
            raise

        started = False

        async def run() -> None:
            nonlocal started
            started = True
            try:
                await self._execute_run(tracker, self._research)
            except Exception:
                log.exception("Odysseus run %s failed", tracker.id)
            finally:
                self._job_lock.release()

        def finish_if_cancelled_before_start(task: asyncio.Task) -> None:
            if task.cancelled() and not started:
                try:
                    tracker.finish("failed", "The run was interrupted.")
                finally:
                    self._job_lock.release()

        task = asyncio.create_task(run())
        task.add_done_callback(finish_if_cancelled_before_start)
        return tracker.id, task

    def rate_limits(self) -> dict:
        return {}

    async def execute_action(self, action: Action) -> dict:
        raise ValueError("Odysseus has no actions")

    async def execute_approval(self, approval: Approval) -> dict:
        if approval.agent != self.name:
            raise ValueError("Approval belongs to another agent")
        if approval.kind == "code_merge":
            return await self.builder.merge(approval)
        if approval.kind == "opportunity":
            if approval.status not in {ApprovalStatus.approved, ApprovalStatus.executed}:
                raise ValueError("Owner approval is required")
            with session() as db:
                begin_immediate(db)
                row = opportunities.for_approval(db, approval)
                opportunities.mark_sent(db, row.id)
                db.commit()
            return {"recorded": True, "owner_decision": "sent_by_owner"}
        if approval.kind in {"spend_proposal", "test_plan"}:
            if approval.status not in {ApprovalStatus.approved, ApprovalStatus.executed}:
                raise ValueError("Owner approval is required")
            with session() as db:
                ideas.record_decision(db, approval, ApprovalStatus.approved)
                db.commit()
            return {"recorded": True, "owner_decision": "approved"}
        if approval.kind != "code_proposal":
            raise ValueError("Unknown Odysseus approval kind")
        proposal = CodeProposal.model_validate(approval.payload).model_dump()
        with session() as db:
            current = load_playbook(db)
            todo = current.data.get("todo", [])
            entry = proposal | {"approval_id": approval.id}
            if entry not in todo:
                save_version(db, current, current.data | {"todo": [*todo, entry]})
                db.commit()
        return {"accepted": True}

    def record_approval_rejection(self, db: Session, approval: Approval, reason: str | None = None) -> None:
        if approval.kind == "opportunity":
            opportunities.record_decision(db, approval, "rejected", reason)
        elif approval.kind in {"spend_proposal", "test_plan"}:
            ideas.record_decision(db, approval, ApprovalStatus.rejected)

    async def revise_approval(self, approval: Approval, instruction: str) -> dict:
        if approval.kind != "opportunity":
            return await super().revise_approval(approval, instruction)
        with session() as db:
            row = opportunities.for_approval(db, approval)
            is_flemish = opportunities.context(db, row).get("dutch_belgium", False)
        return await scout.revise_draft(approval, instruction, dutch_belgium=is_flemish)

    async def status(self) -> dict:
        with session() as db:
            playbook = load_playbook(db)
            experiment = experiments.running_experiment(db)
            portfolio = ideas.portfolio(db)
            money = metrics.money_data(db, portfolio)
            score = db.exec(select(OdysseusExperience.score).where(OdysseusExperience.kind == "night")
                            .order_by(OdysseusExperience.id.desc()).limit(1)).first()
            running = db.exec(select(OdysseusRun).where(OdysseusRun.status == "running")
                              .order_by(OdysseusRun.id.desc()).limit(1)).first()
            return {
                "running": {
                    "run_id": running.id, "mode": running.mode,
                    "started_at": running.started_at.replace(tzinfo=UTC).isoformat(),
                    "current_step": running.current_step,
                } if running else None,
                "ideas_active": sum(map(ideas.is_active, portfolio)),
                "night_score": score,
                "profit_28d_eur": money["profit_28d_eur"],
                "money_metric": money["money_metric"],
                "experiment": experiments.experiment_data(experiment) if experiment else None,
                "phase": "offer chosen" if playbook.data["chosen_offer"] else "research",
                "playbook_version": playbook.version,
                "findings": db.exec(select(func.count()).select_from(OdysseusFinding)).one(),
            }

    def _money_command(self, command: str, verb: str) -> str:
        with session() as db:
            if verb == "money":
                latest = db.exec(select(OdysseusExperience.score).where(OdysseusExperience.kind == "night")
                                 .order_by(OdysseusExperience.id.desc()).limit(1)).first()
                return metrics.render_money_card(metrics.money_data(db, ideas.portfolio(db)), latest)
            match = (_MILESTONE_ENTRY if verb == "milestone" else _MONEY_ENTRY).fullmatch(command)
            if match is None:
                return ('Use “milestone idea 1 interested business” with an optional note.'
                        if verb == "milestone" else
                        'Use “earned €150 from idea 1” or “spent €20 on idea 1” with an optional note.')
            idea_id = match["idea"].lstrip("0")
            idea = None
            if 0 < len(idea_id) <= 19 and int(idea_id) <= 2**63 - 1:
                idea = db.get(OdysseusIdea, int(idea_id))
            if idea is None:
                return "I couldn't find that idea. Use an ID from “ideas”."
            if verb == "milestone":
                for key in constitution.MONEY["milestones"]:
                    pattern = key.replace("_", r"(?:_|\s+)")
                    details = re.fullmatch(rf"{pattern}(?:\s+(.*))?", match["details"], re.IGNORECASE | re.DOTALL)
                    if details:
                        note = (details[1] or "").strip()
                        db.add(OdysseusMilestone(idea_id=idea.id, milestone=key, note=note))
                        reply = f'Recorded the {key.replace("_", " ")} milestone for idea {idea.id}.'
                        break
                else:
                    names = ", ".join(key.replace("_", " ") for key in constitution.MONEY["milestones"])
                    return f"Unknown milestone. Choose one of {names}."
            else:
                amount = Decimal(match["amount"].replace(",", "."))
                as_float = float(amount)
                if amount <= 0 or Decimal(str(as_float)) != amount:
                    return "Enter a positive euro amount with up to two decimal places."
                kind = "income" if verb == "earned" else "cost"
                note = (match["note"] or "").strip()
                db.add(OdysseusMoney(idea_id=idea.id, kind=kind, amount_eur=as_float, note=note))
                reply = f"Recorded €{amount:.2f} in {kind} for idea {idea.id}."
            db.commit()
            return f"{reply} {note}" if note else reply

    def _opportunity_command(self, command: str) -> str:
        sent = re.fullmatch(r"sent\s+#?([0-9]{1,19})", command, re.IGNORECASE)
        outcome = re.fullmatch(
            r"outcome\s+#?([0-9]{1,19})\s+([a-z_]+)(?:\s+€?\s*([0-9]+(?:[.,][0-9]{1,2})?))?",
            command, re.IGNORECASE,
        )
        if not (sent or outcome):
            return 'Use “sent 12”, “outcome 12 replied” or “outcome 12 paid €400”.'
        try:
            with session() as db:
                begin_immediate(db)
                if sent:
                    approval = opportunities.mark_sent(db, int(sent[1]))
                    approval_id = approval.id
                    reply = f"Recorded opportunity {int(sent[1])} as sent."
                else:
                    amount = outcome[3]
                    entry = opportunities.OutcomeEntry(
                        outcome=outcome[2].casefold(),
                        amount_eur=amount.replace(",", ".") if amount else None,
                    )
                    result = opportunities.record_outcome(db, int(outcome[1]), entry)
                    reply = f"Recorded {entry.outcome.replace('_', ' ')} for opportunity {int(outcome[1])}."
                    if "income_recorded" in result:
                        reply += f" Recorded €{result['income_recorded']:g} in income."
                db.commit()
        except (opportunities.OpportunityMissing, opportunities.OpportunityConflict) as exc:
            return f"Could not record the decision · {exc}."
        except ValueError:
            return 'Use a valid outcome and include an amount only for “paid”.'
        if sent:
            notifier.publish("approval", {"id": approval_id, "agent": self.name, "kind": "opportunity"})
        return reply

    def _command(self, message: str) -> str | None:
        command = message.strip()
        if command.casefold().startswith("add idea:"):
            title, _, description = command[len("add idea:"):].partition("—")
            title, description = title.strip(), description.strip()
            if not title or not description:
                return 'Use “add idea: <title> — <description>”.'
            with session() as db:
                begin_immediate(db)
                try:
                    row = ideas.add_owner_idea(db, title, description)
                except ValueError as exc:
                    return str(exc)
                reply = f"Added idea {row.id} · {row.title}."
                db.commit()
                return reply
        verb = command.casefold().split(maxsplit=1)
        if command.casefold() == "money" or (verb and verb[0] in {"earned", "spent", "milestone"}):
            return self._money_command(command, verb[0])
        if verb and verb[0] in {"sent", "outcome"}:
            return self._opportunity_command(command)
        add = re.fullmatch(r"add question:\s*(.*)", command, re.IGNORECASE | re.DOTALL)
        test = re.fullmatch(r"test\s+(.+?)\s+(positive|negative):\s*(.*)", command, re.IGNORECASE | re.DOTALL)
        name = command.casefold()
        if name not in {"questions", "ideas", "lessons", "experiment"} and not add and not test:
            return None
        with session() as db:
            current = load_playbook(db)
            questions = current.data["open_questions"]
            if name == "ideas":
                return ideas.render_portfolio(ideas.portfolio_data(ideas.portfolio(db), card_ranks=opportunities.idea_card_ranks(db)))
            if name == "lessons":
                return render_list(
                    [f"{row.text} Evidence · {row.support} supporting, {row.against} against."
                     for row in active_lessons(db)], "No active lessons.",
                )
            if name == "experiment":
                row = experiments.running_experiment(db)
                if row is None:
                    return "No strategy experiment is running."
                return f"{row.knob} · {row.old} → {row.new}. {row.hypothesis} Expected effect · {row.expected_effect}"
            if test:
                identifier = question_key(test[1]).removeprefix("#")
                idea = next((row for row in ideas.portfolio(db)
                             if identifier in {str(row.id), question_key(row.title)}), None)
                if idea is None:
                    return "I couldn't find that idea. Use its ID or its full title from “ideas”."
                if idea.stage not in {"testing", "promising"}:
                    return f"This idea is {idea.stage}. Test results apply once it reaches testing."
                if not test[3].strip():
                    return "Describe the zero-cost test and its result after the colon."
                ideas.record_test(db, idea, test[2].casefold(), test[3].strip())
                db.commit()
                return f"Recorded the test result. {idea.title} is {idea.stage}."
            if add:
                question = " ".join(add[1].split())
                if not question:
                    return "Enter a question after “add question:”."
                if question_key(question) in {question_key(item) for item in questions}:
                    return "That question is already open."
                if len(questions) >= MAX_OPEN_QUESTIONS:
                    return f"The playbook already has {MAX_OPEN_QUESTIONS} open questions."
                save_version(db, current, current.data | {"open_questions": [*questions, question]})
                db.commit()
                return "Added to the playbook."
            return render_list(questions, "No open questions.")

    async def _answer(self, message: str) -> str:
        with session() as db:
            playbook = load_playbook(db).data
            settings = load_settings()
            strategy = strategy_values(playbook, source_limit=settings.max_sources_per_night,
                                       effort=get_settings().codex_effort)
            prefix = prompt_prefix(db, strategy)
            findings = db.exec(select(OdysseusFinding).order_by(OdysseusFinding.id.desc()).limit(100)).all()
            rows = [row.model_dump(mode="json") for row in findings]
        prompt = (
            prefix
            + "Answer the owner's question only from the supplied findings and playbook. Say when "
            "the record has no answer. Distinguish recorded observations from hypotheses and offer ideas. "
            "Return the IDs of any findings supporting your answer in finding_ids and leave URLs out of "
            "the text.\n"
            + json.dumps({"question": message, "playbook": prompt_data(playbook, strategy), "findings": rows}, ensure_ascii=False)
        )
        result = await run_codex(
            prompt, ensure_strict_json_schema(ChatReply.model_json_schema()),
            label="odysseus:chat", search=False, effort=get_settings().codex_light_effort, allow_shell=False, mcp_tools=[], tag_prompt=False,
        )
        reply = ChatReply.model_validate(result.output)
        by_id = {row.id: row for row in findings}
        sources = {}
        for finding_id in reply.finding_ids:
            if row := by_id.get(finding_id):
                sources.setdefault(row.source_url, row.source_title)
        if not sources:
            return reply.text
        links = [source_link(title, url) for url, title in sources.items()]
        return reply.text + "\n\n## Sources\n\n" + render_list(links, "")

    async def chat(self, message: str) -> AsyncIterator[tuple[str, dict]]:
        yield "status", {"text": "Working…"}
        async with self._chat_lock:
            reply = self._command(message)
            if reply is None:
                reply = await self._answer(message)
            with session() as db:
                db.add_all([
                    ChatMessage(agent=self.name, role="user", text=message),
                    ChatMessage(agent=self.name, role="assistant", text=reply),
                ])
                db.commit()
        yield "done", {"text": reply}
