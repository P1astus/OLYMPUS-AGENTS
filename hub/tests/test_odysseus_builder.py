import asyncio
import subprocess
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from hub.agents.odysseus import builder, constitution
from hub.agents.odysseus.plugin import OdysseusPlugin
from hub.agents.odysseus.runs import RunPaused, RunTracker
from hub.agents.odysseus.store import OdysseusBuild, OdysseusExperience, OdysseusLesson, OdysseusRun
from hub.api import create_app
from hub.core.codex_runner import CodexResult
from hub.core.db import Approval, ApprovalStatus, CodexRun, ScheduledRun, select, session, utcnow
from hub.core.executor import Executor
from hub.core.notify import Notifier
from hub.core.plugin import Registry

CHANGE = "hub/src/hub/agents/odysseus/example.py"
PROTECTED = "hub/src/hub/agents/odysseus/constitution.py"
PLAN = {
    "title": "Explain why evidence was dropped",
    "why": "Recent runs dropped duplicate sources. Showing the reason would make their reports clearer.",
    "change_description": "- Show the reason next to dropped evidence.",
    "acceptance_checks": ["A duplicate source shows its reason."],
}
SECRETS = ("OPENAI_API_KEY", "CODEX_API_KEY", "SERPAPI_KEY", "SERPAPI_API_KEY", "LINKEDIN_CLIENT_SECRET")


def _git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.PIPE).strip()


@dataclass
class Fixture:
    repo: Path
    worker: builder.Builder
    plan: AsyncMock
    files: dict[str, str] = field(default_factory=lambda: {CHANGE: "result = 'changed'\n"})
    calls: list[tuple] = field(default_factory=list)
    test_exit: int = 0

    def worktree(self, row):
        return self.worker.settings.data_dir / "odysseus-builds" / row.build_id


@pytest.fixture
def build_repo(tmp_path, settings, monkeypatch):
    sandbox = tmp_path / "sandbox-exec"
    sandbox.touch(0o700)
    monkeypatch.setattr(builder, "SANDBOX_EXEC", sandbox)
    repo = tmp_path / "main"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Owner")
    _git(repo, "config", "user.email", "owner@example.test")
    for path in (CHANGE, PROTECTED):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("result = 'base'\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial commit")
    settings.data_dir = tmp_path / "data"
    settings.codex_bin = "fixture-codex"
    settings.app_passcode = "test"
    bus = Notifier()
    monkeypatch.setattr(bus, "push", AsyncMock())
    plan = AsyncMock(return_value=CodexResult(PLAN, None, {}, None, []))
    monkeypatch.setattr(builder, "run_codex", plan)
    fixture = Fixture(repo, builder.Builder(repo, settings, bus=bus), plan)
    real_run = builder._run

    async def run(*args, cwd, env, timeout):
        assert cwd.is_relative_to(tmp_path)
        fixture.calls.append((args, cwd, env, timeout))
        assert not set(SECRETS).intersection(env)
        if args[0] == settings.codex_bin:
            for path, content in fixture.files.items():
                target = cwd / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
            stdout = (
                '{"type":"item.completed","item":{"type":"agent_message","text":"- Showed why sources were dropped."}}\n'
                '{"type":"turn.completed","usage":{"input_tokens":42,"output_tokens":5}}\n'
            )
            return subprocess.CompletedProcess(args, 0, stdout, "")
        if args[0] == str(sandbox):
            assert cwd.parent != repo
            assert Path(env["HUB_ROOT"]).is_dir()
            assert not Path(env["HUB_ROOT"]).is_relative_to(repo)
            assert env["PYTHONPATH"] == str(cwd / "src")
            return subprocess.CompletedProcess(
                args, fixture.test_exit, "1 failed in 0.1s\n" if fixture.test_exit else "449 passed in 9.1s\n", "",
            )
        assert args[0] == "git"
        return await real_run(*args, cwd=cwd, env=env, timeout=timeout)

    monkeypatch.setattr(builder, "_run", run)
    monkeypatch.delenv("HUB_SERVICE_LABEL", raising=False)
    for name in SECRETS:
        monkeypatch.setenv(name, "fake-secret")
    return fixture


def _research(*, days_ago=0, status="done", mode="deep", trigger="schedule"):
    with session() as db:
        row = OdysseusRun(mode=mode, trigger=trigger, status=status, started_at=utcnow() - timedelta(days=days_ago))
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id


def _rows():
    with session() as db:
        return db.exec(select(OdysseusBuild).order_by(OdysseusBuild.started_at)).all()


def _approval(row):
    with session() as db:
        return db.get(Approval, row.approval_id)


def _assert_clean(fixture, row, *, keep_branch=False):
    assert not fixture.worktree(row).exists()
    assert _git(fixture.repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert bool(_git(fixture.repo, "branch", "--list", row.branch)) is keep_branch
    assert not _git(fixture.repo, "status", "--porcelain")
    assert not (fixture.repo / ".git/MERGE_HEAD").exists()


@pytest.mark.parametrize(("problem", "reason"), [
    ("protected", f"touched protected file {PROTECTED}"),
    ("oversize", "change too large"),
    ("tests", "hub tests failed: 1 failed in 0.1s"),
    ("dirty", "main has uncommitted changes"),
])
async def test_failed_builds_clean_up_and_never_request_approval(build_repo, problem, reason):
    f = build_repo
    if problem == "protected":
        f.files[PROTECTED] = "changed\n"
    if problem == "oversize":
        f.files[CHANGE] = "large\n" * constitution.BUILD_MAX_DIFF_LINES
    if problem == "tests":
        f.test_exit = 1
    if problem == "dirty":
        (f.repo / CHANGE).write_text("owner edits")
    await f.worker.nightly(_research())
    row, = _rows()
    assert (row.status, row.reason, row.approval_id) == ("failed", reason, None)
    if problem == "dirty":
        assert (f.repo / CHANGE).read_text() == "owner edits"
        assert not any("add" in args for args, *_ in f.calls)
    else:
        _assert_clean(f, row)
    assert f.worker.bus.push.await_count == 0
    assert any("-m" in args and "pytest" in args for args, *_ in f.calls) is (problem == "tests")


async def test_plan_evidence_approval_contract_and_subprocesses(build_repo):
    f = build_repo
    f.files["hub/another_module.py"] = "description = 'plain'\n" * 410
    with session() as db:
        db.add_all([
            OdysseusLesson(text="Explain duplicate sources", direction="prefer", scope={}),
            OdysseusLesson(text="Old lesson", direction="prefer", scope={}, created_at=utcnow() - timedelta(days=8)),
            OdysseusExperience(kind="critic_drop", context={"run_id": 1}, outcome={"reasons": ["Thin evidence"]}),
            OdysseusExperience(kind="opportunity_validation", outcome={"kept": False, "reason": "dead_site"}),
            OdysseusExperience(kind="source", outcome={"kept": False, "reason": "duplicate"}),
        ])
        db.commit()
    await f.worker.nightly(_research(status="paused"))
    row, = _rows()
    assert row.status == "waiting_for_you" and row.finished_at and not row.commit
    approval = _approval(row)
    assert (approval.agent, approval.kind, approval.title) == ("odysseus", "code_merge", f"Odysseus built: {row.title}")
    assert approval.payload["what_changed"] == ["Showed why sources were dropped."]
    assert approval.payload["branch"] == row.branch
    assert approval.payload["base_commit"] == _git(f.repo, "rev-parse", "HEAD")
    assert approval.payload["outside_own_folder"] is True
    assert approval.payload["files"] == [
        {"path": "hub/another_module.py", "added": 410, "removed": 0, "outside_own_folder": True},
        {"path": CHANGE, "added": 1, "removed": 1, "outside_own_folder": False},
    ]
    assert approval.payload["tests"] == {"passed": True, "summary": "449 passed in 9.1s"}
    assert approval.payload["diff_truncated"] and len(approval.payload["diff"].splitlines()) == 400
    assert "2 files changed" in approval.payload["diff_stat"]
    assert _git(f.worktree(row), "log", "-1", "--format=%an <%ae>") == "Odysseus <odysseus@localhost>"
    assert f.worker.bus.push.await_args.args[0] == approval.title
    args, kwargs = f.plan.await_args
    assert all(value in args[0] for value in ("Explain duplicate sources", "paused", "Thin evidence", "dead_site", "duplicate"))
    assert "Old lesson" not in args[0]
    assert kwargs["label"] == "odysseus:build-plan" and kwargs["search"] is False
    assert kwargs["effort"] == f.worker.settings.codex_effort
    assert set(args[1]["required"]) == set(PLAN)
    cmd, cwd, _, _ = next(call for call in f.calls if call[0][0] == f.worker.settings.codex_bin)
    assert cmd[:7] == (f.worker.settings.codex_bin, "exec", "-s", "workspace-write", "-C", str(cwd),
                       "--skip-git-repo-check")
    assert "-m" in cmd and f.worker.settings.codex_model in cmd
    assert ".env" in cmd[-1] and PROTECTED in cmd[-1]
    pytest_cmd = next(call for call in f.calls if call[0][0] == str(builder.SANDBOX_EXEC))
    assert pytest_cmd[0] == (
        str(builder.SANDBOX_EXEC), "-p", "(version 1) (allow default) (deny network*)",
        str(f.repo / "hub/.venv/bin/python"), "-m", "pytest", "-q",
    )
    assert pytest_cmd[3] == 600
    with session() as db:
        usage = db.exec(select(CodexRun).where(CodexRun.label == "odysseus:build")).one()
        assert (usage.input_tokens, usage.output_tokens) == (42, 5)
        tracker = db.exec(select(OdysseusRun).order_by(OdysseusRun.id.desc())).first()
        assert tracker.status == "done" and all(step["text"].startswith(f"Building: {row.title}") for step in tracker.steps)


def _app(fixture):
    registry = Registry()
    agent = OdysseusPlugin()
    agent.builder = fixture.worker
    registry.register(agent)
    app = create_app(settings=fixture.worker.settings, registry=registry, start_background=False)
    app.state.executor = Executor(None, fixture.worker.bus, dry_run=True)
    return app


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": "Bearer test"})


async def test_builder_fails_closed_without_sandbox_exec(build_repo, monkeypatch):
    f = build_repo
    monkeypatch.setattr(builder, "SANDBOX_EXEC", f.repo / "missing-sandbox")
    await f.worker.nightly(_research())
    row, = _rows()
    assert row.status == "failed" and row.approval_id is None
    assert "sandbox-exec is unavailable" in row.reason
    assert not any("pytest" in args for args, *_ in f.calls)


@pytest.mark.parametrize("filename", [
    "conftest.py", "Conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", ".gitattributes",
])
@pytest.mark.parametrize("parent", ["", "hub/tests/nested/"])
async def test_builder_protects_test_configuration_and_git_attributes(build_repo, filename, parent):
    f = build_repo
    changed = parent + filename
    f.files[changed] = "# config change\n"
    await f.worker.nightly(_research())
    row, = _rows()
    assert (row.status, row.reason) == ("failed", f"touched protected file {changed}")
    assert not any("pytest" in args for args, *_ in f.calls)


async def test_builder_rejects_binary_numstat(build_repo):
    f = build_repo
    f.files["hub/fixture.bin"] = "\x00\x01"
    await f.worker.nightly(_research())
    row, = _rows()
    assert (row.status, row.reason) == ("failed", "binary or hidden diff for hub/fixture.bin")
    assert not any("pytest" in args for args, *_ in f.calls)


async def test_truncated_diff_cannot_be_approved_through_api_or_executor(build_repo):
    f = build_repo
    f.files[CHANGE] = "description = 'plain'\n" * 410
    await f.worker.nightly(_research())
    row, = _rows()
    assert _approval(row).payload["diff_truncated"] is True
    app = _app(f)
    async with _client(app) as client:
        response = await client.post(f"/api/approvals/{row.approval_id}", json={"decision": "approve"})
    assert response.status_code == 409 and "full code diff" in response.json()["detail"]
    assert _approval(row).status == ApprovalStatus.pending
    with session() as db:
        db.get(Approval, row.approval_id).status = ApprovalStatus.approved
        db.commit()
    final = await app.state.executor.run_approval(app.state.registry.get("odysseus"), _approval(row))
    assert final.status == ApprovalStatus.pending and final.result["status_code"] == 409
    assert _rows()[0].status == "waiting_for_you"


async def test_pending_build_blocks_later_nights_and_attempt_consumes_night(build_repo):
    f = build_repo
    first = _research(days_ago=1)
    await f.worker.nightly(first)
    row, = _rows()
    await f.worker.nightly(_research())
    assert f.plan.await_count == 1
    app = _app(f)
    async with _client(app) as client:
        rejected = await client.post(f"/api/approvals/{row.approval_id}", json={"decision": "reject"})
        assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
        assert (await client.get("/api/odysseus/builds")).json()[0]["status"] == "rejected"
        history = (await client.get("/api/odysseus/history?type=learning")).json()
        assert [event["type"] for event in history] == ["build_rejected", "build_waiting", "build_started"]
    _assert_clean(f, row)
    assert _rows()[0].status == "rejected"
    await f.worker.nightly(first)
    assert f.plan.await_count == 1
    await f.worker.nightly(_research())
    assert f.plan.await_count == 2


async def test_scheduled_paused_deep_run_calls_builder_but_manual_and_daytime_do_not(build_repo, monkeypatch):
    agent = OdysseusPlugin()
    agent.builder = build_repo.worker
    run_builder = AsyncMock()
    monkeypatch.setattr(agent.builder, "nightly", run_builder)
    monkeypatch.setattr(RunTracker, "check_usage", AsyncMock())

    async def research(settings, *, tracker, night=False):
        if night:
            raise RunPaused("Near the limit")

    monkeypatch.setattr(agent, "_research", research)
    await agent.run_scout()
    _, manual = await agent.start_manual("deep")
    await manual
    run_builder.assert_not_awaited()
    await agent.run_night()
    run_builder.assert_awaited_once()
    with session() as db:
        run = db.get(OdysseusRun, run_builder.await_args.args[0])
        assert (run.status, run.mode, run.trigger) == ("paused", "deep", "schedule")


async def test_empty_plan_does_not_create_build(build_repo):
    f = build_repo
    f.plan.return_value = CodexResult(dict.fromkeys(PLAN, "") | {"acceptance_checks": []}, None, {}, None, [])
    await f.worker.nightly(_research())
    assert not _rows() and not f.calls


async def test_approve_merges_moved_main_in_dry_run_and_restarts_at_idle(build_repo, monkeypatch):
    f = build_repo
    await f.worker.nightly(_research())
    row, = _rows()
    (f.repo / "owner.txt").write_text("owner work\n")
    _git(f.repo, "add", "owner.txt")
    _git(f.repo, "commit", "-m", "Unrelated owner change")
    monkeypatch.setenv("HUB_SERVICE_LABEL", "com.user.agent-hub")
    restarted = AsyncMock()
    polling = asyncio.Queue()
    resume = asyncio.Queue()

    async def sleep(seconds):
        await polling.put(seconds)
        await resume.get()

    async def restart_when_idle(tasks):
        await builder.restart_when_idle(tasks, sleep=sleep, restart=restarted)

    monkeypatch.setattr("hub.api.restart_when_idle", restart_when_idle)
    app = _app(f)
    research_id = _research(status="running")
    with session() as db:
        scheduled = ScheduledRun(agent="fake", status="running", job="test", run_at=utcnow())
        db.add(scheduled)
        db.commit()
        db.refresh(scheduled)
        scheduled_id = scheduled.id
    chat = asyncio.create_task(asyncio.Event().wait())
    app.state.bg_tasks.add(chat)
    try:
        async with _client(app) as client:
            response = await client.post(f"/api/approvals/{row.approval_id}", json={"decision": "approve"})
            assert response.status_code == 200, response.text
            sha = _git(f.repo, "rev-parse", "HEAD")
            assert response.json() == {"merged": True, "commit": sha}
            assert _git(f.repo, "rev-parse", "HEAD^2") == row.candidate_commit
            assert (f.repo / CHANGE).read_text() == f.files[CHANGE]
            assert _approval(row).status == ApprovalStatus.executed
            assert (await client.get("/api/odysseus/builds?limit=1")).json() == [{
                "build_id": row.build_id, "title": row.title, "status": "merged", "reason": None,
                "started_at": row.started_at.replace(tzinfo=utcnow().tzinfo).isoformat(),
                "finished_at": _rows()[0].finished_at.replace(tzinfo=utcnow().tzinfo).isoformat(),
                "approval_id": row.approval_id, "commit": sha,
            }]
            assert (await client.get("/api/odysseus/history")).json()[0]["type"] == "build_merged"
        _assert_clean(f, row, keep_branch=True)
        restart_task = next(task for task in app.state.bg_tasks if task is not chat)
        assert await asyncio.wait_for(polling.get(), 2) == 30
        chat.cancel()
        await asyncio.gather(chat, return_exceptions=True)
        await resume.put(None)
        assert await asyncio.wait_for(polling.get(), 2) == 30
        with session() as db:
            db.get(OdysseusRun, research_id).status = "done"
            db.commit()
        await resume.put(None)
        assert await asyncio.wait_for(polling.get(), 2) == 30
        restarted.assert_not_awaited()
        with session() as db:
            db.get(ScheduledRun, scheduled_id).status = "done"
            db.commit()
        await resume.put(None)
        await asyncio.wait_for(restart_task, 2)
        restarted.assert_awaited_once_with()
    finally:
        tasks = list(app.state.bg_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_merge_conflict_aborts_and_leaves_owner_decision_pending(build_repo, monkeypatch):
    f = build_repo
    await f.worker.nightly(_research())
    row, = _rows()
    (f.repo / CHANGE).write_text("result = 'owner'\n")
    _git(f.repo, "add", CHANGE)
    _git(f.repo, "commit", "-m", "Conflicting owner change")
    old = _git(f.repo, "rev-parse", "HEAD")
    restart = AsyncMock()
    monkeypatch.setattr("hub.api.restart_when_idle", restart)
    async with _client(_app(f)) as client:
        url = f"/api/approvals/{row.approval_id}"
        result = await client.post(url, json={"decision": "approve"})
        assert result.status_code == 409
        assert result.json() == {"detail": "the build conflicts with current main"}
        assert _approval(row).status == ApprovalStatus.pending
        assert _rows()[0].status == "waiting_for_you"
        assert _git(f.repo, "rev-parse", "HEAD") == old
        assert not _git(f.repo, "status", "--porcelain")
        assert not (f.repo / ".git/MERGE_HEAD").exists()
        assert f.worktree(row).is_dir()
        assert (await client.post(url, json={"decision": "reject"})).status_code == 200
    _assert_clean(f, row)
    restart.assert_not_awaited()


async def test_explicit_approval_recovers_a_merge_that_git_already_completed(build_repo):
    f = build_repo
    await f.worker.nightly(_research())
    row, = _rows()
    with session() as db:
        db.get(Approval, row.approval_id).status = ApprovalStatus.approved
        db.commit()
    _git(f.repo, "merge", "--no-ff", row.branch, "-m", f"Merge Odysseus build: {row.title}")
    merge_commit = _git(f.repo, "rev-parse", "HEAD")
    _git(f.repo, "commit", "--allow-empty", "-m", "Subsequent owner commit")
    app = _app(f)
    async with _client(app) as client:
        url = f"/api/approvals/{row.approval_id}"
        result = await client.post(url, json={"decision": "approve"})
        assert result.status_code == 200 and result.json() == {"merged": True, "commit": merge_commit}
    await asyncio.gather(*app.state.bg_tasks)
    assert _rows()[0].commit == merge_commit
    assert _approval(row).status == ApprovalStatus.executed
    _assert_clean(f, row, keep_branch=True)


async def test_restart_skipped_without_launchd(build_repo):
    restart = AsyncMock()
    await builder.restart_when_idle(set(), restart=restart)
    restart.assert_not_awaited()
