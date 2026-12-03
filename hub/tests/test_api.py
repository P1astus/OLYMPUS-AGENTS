import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import agents
import pytest
from fastapi.testclient import TestClient
from openai.types.responses import ResponseTextDeltaEvent
from pydantic import BaseModel
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, create_engine

import hub.core.db as db
from hub.api import create_app
from hub.config import Settings
from hub.core.db import (
    Action,
    AgentSetting,
    Approval,
    ApprovalStatus,
    ChatMessage,
    PushSubscription,
    select,
    session,
)
from hub.core.plugin import Plugin, RateLimit, Registry, ScheduledJob

PASS = "s3cret"
H = {"Authorization": f"Bearer {PASS}"}


class FakeSettings(BaseModel):
    persona: str = "default persona"
    comments_per_day: int = 4


class FakePlugin(Plugin):
    name = "fake"
    title = "Fake Agent"
    settings_schema = FakeSettings

    def __init__(self):
        self.job_ran = False

    def rate_limits(self):
        return {"comment": RateLimit(per_day=4)}

    def chat_agent(self):
        return object()

    def scheduled_jobs(self):
        async def run():
            self.job_ran = True

        return [ScheduledJob(name="session", run=run)]

    async def execute_action(self, action):
        return {}

    async def execute_approval(self, approval):
        return {}

    async def revise_approval(self, approval, instruction):
        return {**approval.payload, "text": f"revised: {instruction}"}

    async def status(self):
        return {"token": "ok"}


class FakeGuard:
    def counters(self, plugin):
        return {"comment": {"today": 1, "cap_today": 4, "week": 2, "cap_week": 20}}


class FakeScheduler:
    def __init__(self, when):
        self.when = when

    def upcoming(self, agent=None, limit=10):
        return [SimpleNamespace(run_at=self.when, job="engage")]


class FakeExecutor:
    def __init__(self):
        self.calls = []

    async def run_approval(self, plugin, approval):
        self.calls.append(approval.id)
        with session() as s:
            a = s.get(Approval, approval.id)
            a.status = ApprovalStatus.executed
            a.result = {"url": "https://li/post"}
            s.add(a)
            s.commit()
            s.refresh(a)
            return a


class FakeBus:
    def __init__(self):
        self.published = []

    def publish(self, event, data):
        self.published.append((event, data))

    async def subscribe(self):
        yield ("action", {"id": 1})
        yield ("alert", {"message": "hi"})


class FakeLinkedIn:
    exchanged: list[str] = []

    def authorize_url(self, state):
        return f"https://linkedin.example/auth?state={state}"

    async def exchange_code(self, code):
        FakeLinkedIn.exchanged.append(code)


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(db, "_engine", engine)
    settings = Settings(
        _env_file=None,
        llm_provider="openai",
        app_passcode=PASS,
        dry_run=True,
        data_dir=tmp_path,
        linkedin_client_id="cid",
        vapid_public_key="PUBKEY",
    )
    reg = Registry()
    plugin = FakePlugin()
    reg.register(plugin)
    app = create_app(start_background=False, registry=reg, settings=settings)
    app.state.guard = FakeGuard()
    app.state.scheduler = FakeScheduler(datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc))
    app.state.executor = FakeExecutor()
    app.state.notifier = FakeBus()
    app.state.linkedin_api_factory = FakeLinkedIn
    FakeLinkedIn.exchanged = []
    with TestClient(app, follow_redirects=False) as client:
        yield SimpleNamespace(client=client, app=app, plugin=plugin, bus=app.state.notifier)


def add_approval(**kw):
    with session() as s:
        a = Approval(agent="fake", kind="post", title="t", payload={"text": "hello"}, **kw)
        s.add(a)
        s.commit()
        s.refresh(a)
        return a.id


# ---- auth ----------------------------------------------------------------
def test_health_is_open(ctx):
    assert ctx.client.get("/api/health").json() == {"ok": True, "dry_run": True}


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/api/agents"),
        ("post", "/api/agents/fake/pause"),
        ("get", "/api/agents/fake/settings"),
        ("get", "/api/approvals"),
        ("get", "/api/activity"),
        ("get", "/api/events"),
        ("get", "/api/push/vapid-public-key"),
        ("get", "/api/chat/history?agent=fake"),
        ("get", "/api/linkedin/oauth/start"),
    ],
)
def test_requires_auth(ctx, method, path):
    assert getattr(ctx.client, method)(path).status_code == 401
    bad = getattr(ctx.client, method)(path, headers={"Authorization": "Bearer nope"})
    assert bad.status_code == 401


@pytest.mark.parametrize("passcode", ["", "change-me"])
@pytest.mark.parametrize("dry_run", [True, False])
def test_passcode_login_refuses_unconfigured_credentials_in_all_modes(tmp_path, passcode, dry_run):
    settings = Settings(
        _env_file=None, data_dir=tmp_path, app_passcode=passcode, dry_run=dry_run,
        trusted_tailscale_logins="owner@example.com",
    )
    app = create_app(start_background=False, registry=Registry(), settings=settings)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        login = client.get("/api/agents", headers={"Authorization": "Bearer change-me"})
        assert login.status_code == 403 and "APP_PASSCODE" in login.json()["detail"]
        assert client.get("/api/events", params={"token": "change-me"}).status_code == 403
        assert client.get("/api/agents", headers={
            "Host": "hub.example.ts.net", "Tailscale-User-Login": "owner@example.com",
        }).status_code == 200


# ---- agents --------------------------------------------------------------
def test_agents_list(ctx):
    r = ctx.client.get("/api/agents", headers=H)
    assert r.status_code == 200
    [a] = r.json()
    assert a["name"] == "fake" and a["title"] == "Fake Agent" and a["paused"] is False
    assert a["counters"]["comment"]["cap_today"] == 4
    assert a["next_runs"] == ["2030-01-01T09:00:00+00:00"]
    assert a["next_runs_detail"] == [{"at": "2030-01-01T09:00:00+00:00", "job": "engage"}]
    assert a["status"] == {"token": "ok"}


def test_pause_resume(ctx):
    assert ctx.client.post("/api/agents/fake/pause", headers=H).json() == {"ok": True}
    assert ctx.client.get("/api/agents", headers=H).json()[0]["paused"] is True
    with session() as s:
        assert s.get(AgentSetting, "fake").paused is True
    ctx.client.post("/api/agents/fake/resume", headers=H)
    assert ctx.client.get("/api/agents", headers=H).json()[0]["paused"] is False
    assert ctx.client.post("/api/agents/nope/pause", headers=H).status_code == 404


def test_run_now_runs_first_job_and_publishes_events(ctx):
    assert ctx.client.post("/api/agents/fake/run-now", headers=H).json() == {"ok": True}
    for _ in range(100):
        if ctx.plugin.job_ran and len(ctx.bus.published) >= 2:
            break
        time.sleep(0.02)
    assert ctx.plugin.job_ran
    assert [(e, d["state"]) for e, d in ctx.bus.published] == [("run", "start"), ("run", "finish")]


# ---- settings ------------------------------------------------------------
def test_settings_get_defaults_then_put(ctx):
    r = ctx.client.get("/api/agents/fake/settings", headers=H).json()
    assert r["data"] == {"persona": "default persona", "comments_per_day": 4}
    assert r["schema"]["properties"]["persona"]["type"] == "string"
    put = ctx.client.put(
        "/api/agents/fake/settings", headers=H, json={"persona": "bold", "comments_per_day": 6}
    )
    assert put.status_code == 200
    again = ctx.client.get("/api/agents/fake/settings", headers=H).json()
    assert again["data"] == {"persona": "bold", "comments_per_day": 6}
    with session() as s:
        assert s.get(AgentSetting, "fake").data["persona"] == "bold"


def test_settings_put_validates(ctx):
    r = ctx.client.put("/api/agents/fake/settings", headers=H, json={"comments_per_day": "lots"})
    assert r.status_code == 422
    assert ctx.client.get("/api/agents/fake/settings", headers=H).json()["data"]["comments_per_day"] == 4


# ---- approvals -----------------------------------------------------------
def test_list_approvals_filters_status(ctx):
    pid = add_approval()
    add_approval(status=ApprovalStatus.rejected)
    pending = ctx.client.get("/api/approvals", headers=H).json()
    assert [a["id"] for a in pending] == [pid]
    assert pending[0]["status"] == "pending"
    assert len(ctx.client.get("/api/approvals?status=all", headers=H).json()) == 2


def test_approve_runs_executor(ctx):
    aid = add_approval()
    [reviewed] = ctx.client.get("/api/approvals", headers=H).json()
    r = ctx.client.post(f"/api/approvals/{aid}", headers=H,
                        json={"decision": "approve", "payload_hash": reviewed["payload_hash"]})
    assert r.status_code == 200
    assert r.json()["status"] == "executed" and r.json()["result"] == {"url": "https://li/post"}
    assert ctx.app.state.executor.calls == [aid]
    with session() as s:
        assert s.get(Approval, aid).decided_at is not None
    assert [d["status"] for e, d in ctx.bus.published if e == "approval"] == ["approved", "executed"]
    # cannot decide twice
    again = ctx.client.post(f"/api/approvals/{aid}", headers=H, json={"decision": "approve"})
    assert again.status_code == 409


def test_publish_approval_requires_hash_for_exact_saved_edits(ctx):
    aid = add_approval()
    url = f"/api/approvals/{aid}"
    [reviewed] = ctx.client.get("/api/approvals", headers=H).json()
    original_hash = reviewed["payload_hash"]
    approve = {"decision": "approve"}
    assert ctx.client.post(url, headers=H, json=approve).status_code == 409
    updated = {"text": "edited text", "hashtags": ["edited"]}
    edit = {"decision": "edit", "payload": updated, "payload_hash": original_hash}
    saved = ctx.client.post(url, headers=H, json=edit).json()
    assert saved["payload_hash"] != original_hash
    assert ctx.client.post(url, headers=H, json=edit).status_code == 409
    assert ctx.client.post(url, headers=H, json=approve | {"payload_hash": original_hash}).status_code == 409
    assert ctx.app.state.executor.calls == []
    approved = ctx.client.post(url, headers=H, json=approve | {"payload_hash": saved["payload_hash"]})
    assert approved.status_code == 200 and approved.json()["payload"] == updated
    assert ctx.app.state.executor.calls == [aid]


def test_reject(ctx):
    aid = add_approval()
    r = ctx.client.post(f"/api/approvals/{aid}", headers=H, json={"decision": "reject"})
    assert r.json()["status"] == "rejected" and r.json()["decided_at"]
    assert ctx.app.state.executor.calls == []


def test_edit_payload_stays_pending(ctx):
    aid = add_approval()
    r = ctx.client.post(
        f"/api/approvals/{aid}", headers=H, json={"decision": "edit", "payload": {"text": "new"}}
    )
    assert r.json()["status"] == "pending" and r.json()["payload"] == {"text": "new"}
    with session() as s:
        assert s.get(Approval, aid).payload == {"text": "new"}


def test_edit_with_instruction_uses_plugin(ctx):
    aid = add_approval()
    r = ctx.client.post(
        f"/api/approvals/{aid}", headers=H, json={"decision": "edit", "instruction": "shorter"}
    )
    assert r.json()["payload"]["text"] == "revised: shorter"
    assert r.json()["status"] == "pending"


def test_edit_needs_payload_or_instruction_and_404(ctx):
    aid = add_approval()
    assert ctx.client.post(f"/api/approvals/{aid}", headers=H, json={"decision": "edit"}).status_code == 422
    assert ctx.client.post("/api/approvals/999", headers=H, json={"decision": "reject"}).status_code == 404
    assert ctx.client.post(f"/api/approvals/{aid}", headers=H, json={"decision": "bogus"}).status_code == 422


# ---- activity ------------------------------------------------------------
def test_activity_pagination_newest_first(ctx):
    base = datetime(2030, 1, 1, tzinfo=timezone.utc)
    with session() as s:
        for i in range(5):
            s.add(
                Action(
                    agent="fake" if i != 2 else "other",
                    kind="comment",
                    payload={"i": i},
                    created_at=base + timedelta(minutes=i),
                )
            )
        s.commit()
    page1 = ctx.client.get("/api/activity?limit=2", headers=H).json()
    assert [a["payload"]["i"] for a in page1] == [4, 3]
    assert page1[0]["created_at"].startswith("2030-01-01T00:04:00")
    assert page1[0]["created_at"].endswith("+00:00") and page1[0]["status"] == "queued"
    page2 = ctx.client.get(f"/api/activity?limit=2&before_id={page1[-1]['id']}", headers=H).json()
    assert [a["payload"]["i"] for a in page2] == [2, 1]
    only = ctx.client.get("/api/activity?agent=other", headers=H).json()
    assert [a["payload"]["i"] for a in only] == [2]


# ---- push ----------------------------------------------------------------
def test_push_key_and_subscribe_upsert(ctx):
    assert ctx.client.get("/api/push/vapid-public-key", headers=H).json()["public_key"] == "PUBKEY"
    body = {"endpoint": "https://push/1", "keys": {"p256dh": "a", "auth": "b"}}
    assert ctx.client.post("/api/push/subscribe", headers=H, json=body).json() == {"ok": True}
    body["keys"] = {"p256dh": "a2", "auth": "b2"}
    ctx.client.post("/api/push/subscribe", headers=H, json=body)
    with session() as s:
        rows = s.exec(select(PushSubscription)).all()
    assert len(rows) == 1 and rows[0].keys == {"p256dh": "a2", "auth": "b2"}
    bad = ctx.client.post("/api/push/subscribe", headers=H, json={"endpoint": "x"})
    assert bad.status_code == 422


# ---- oauth ---------------------------------------------------------------
def test_oauth_flow_validates_state(ctx):
    r = ctx.client.get(f"/api/linkedin/oauth/start?token={PASS}")
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith("https://linkedin.example/auth?state=")
    state = loc.split("state=")[1]

    assert ctx.client.get("/api/linkedin/oauth/callback?state=bogus&code=c").status_code == 400
    assert ctx.client.get("/api/linkedin/oauth/callback?code=c").status_code == 400
    assert FakeLinkedIn.exchanged == []

    ok = ctx.client.get(f"/api/linkedin/oauth/callback?state={state}&code=THECODE")
    assert ok.status_code == 302 and ok.headers["location"] == "/#/settings?linkedin=connected"
    assert FakeLinkedIn.exchanged == ["THECODE"]
    # state is single use
    assert ctx.client.get(f"/api/linkedin/oauth/callback?state={state}&code=c").status_code == 400


def test_oauth_state_expires(ctx):
    r = ctx.client.get("/api/linkedin/oauth/start", headers=H)
    state = r.headers["location"].split("state=")[1]
    ctx.app.state.oauth_states[state] = time.monotonic() - 1
    assert ctx.client.get(f"/api/linkedin/oauth/callback?state={state}&code=c").status_code == 400


# ---- events + chat -------------------------------------------------------
def parse_sse(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        ev, data = None, None
        for line in block.split("\n"):
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
        if ev and data:
            out.append((ev, json.loads(data)))
    return out


def test_events_stream(ctx):
    r = ctx.client.get(f"/api/events?token={PASS}")
    assert r.status_code == 200
    assert parse_sse(r.text) == [("action", {"id": 1}), ("alert", {"message": "hi"})]


def _delta(text, n):
    return agents.RawResponsesStreamEvent(
        data=ResponseTextDeltaEvent(
            content_index=0,
            delta=text,
            item_id="i",
            logprobs=[],
            output_index=0,
            sequence_number=n,
            type="response.output_text.delta",
        )
    )


def test_chat_streams_deltas_then_done(ctx, monkeypatch):
    captured = {}

    class FakeResult:
        final_output = "Hello there"

        async def stream_events(self):
            yield _delta("Hello", 1)
            yield SimpleNamespace(type="run_item_stream_event", data=None)
            yield _delta(" there", 2)

    def fake_run_streamed(agent, message, **kw):
        captured["message"] = message
        captured["session"] = kw["session"]
        return FakeResult()

    monkeypatch.setattr(agents.Runner, "run_streamed", staticmethod(fake_run_streamed))
    r = ctx.client.post("/api/chat", headers=H, json={"agent": "fake", "message": "hi"})
    assert r.status_code == 200
    assert parse_sse(r.text) == [
        ("delta", {"text": "Hello"}),
        ("delta", {"text": " there"}),
        ("done", {"text": "Hello there"}),
    ]
    assert captured["message"] == "hi"
    assert captured["session"].session_id == "chat-fake"


def test_chat_error_event_and_unknown_agent(ctx, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("model down")

    monkeypatch.setattr(agents.Runner, "run_streamed", staticmethod(boom))
    r = ctx.client.post("/api/chat", headers=H, json={"agent": "fake", "message": "hi"})
    [(ev, data)] = parse_sse(r.text)
    assert ev == "error" and "model down" in data["message"]
    assert ctx.client.post("/api/chat", headers=H, json={"agent": "x", "message": "hi"}).status_code == 404


def test_chat_history_simplifies_items(ctx, tmp_path):
    sess = agents.SQLiteSession("chat-fake", str(tmp_path / "chat.db"))
    asyncio.run(
        sess.add_items(
            [
                {"role": "user", "content": "hi"},
                {"type": "function_call", "name": "t", "arguments": "{}", "call_id": "c"},
                {
                    "role": "assistant",
                    "type": "message",
                    "content": [{"type": "output_text", "text": "hello!", "annotations": []}],
                },
            ]
        )
    )
    sess.close()
    r = ctx.client.get("/api/chat/history?agent=fake", headers=H)
    assert r.json() == [{"role": "user", "text": "hi"}, {"role": "assistant", "text": "hello!"}]


def test_codex_chat_streams_plugin_events_and_reads_hub_history(ctx, monkeypatch):
    ctx.app.state.settings.llm_provider = "codex"

    async def chat(message):
        yield "status", {"text": "Reading your feed…"}
        yield "done", {"text": f"Answer to {message}"}

    monkeypatch.setattr(ctx.plugin, "chat", chat)
    r = ctx.client.post("/api/chat", headers=H, json={"agent": "fake", "message": "hi"})
    assert parse_sse(r.text) == [
        ("status", {"text": "Reading your feed…"}),
        ("done", {"text": "Answer to hi"}),
    ]
    with session() as db:
        db.add_all([
            ChatMessage(agent="fake", role="user", text="hi"),
            ChatMessage(agent="other", role="user", text="separate chat"),
            ChatMessage(agent="fake", role="assistant", text="Answer to hi"),
        ])
        db.commit()
    assert ctx.client.get("/api/chat/history?agent=fake", headers=H).json() == [
        {"role": "user", "text": "hi"}, {"role": "assistant", "text": "Answer to hi"},
    ]


def test_root_without_built_app(ctx):
    r = ctx.client.get("/")
    # either the built SPA (if app/dist exists) or the placeholder text
    assert r.status_code == 200
    assert ctx.client.get("/api/does-not-exist").status_code in (401, 404)


def _client_from(ctx, host):
    return TestClient(ctx.app, follow_redirects=False, client=(host, 50000))


def test_trusted_tailscale_user_needs_no_passcode(ctx):
    ctx.app.state.settings.trusted_tailscale_logins = "Owner@Example.com, other@example.com"
    hdr = {"Host": "hub.example.ts.net", "Tailscale-User-Login": "owner@example.com"}
    with _client_from(ctx, "127.0.0.1") as c:
        assert c.get("/api/agents", headers=hdr).status_code == 200
        assert c.get("/api/whoami", headers=hdr).json() == {
            "tailscale_user": "owner@example.com", "trusted": True,
        }
        # an untrusted tailnet login still needs the passcode
        bad = hdr | {"Tailscale-User-Login": "stranger@example.com"}
        assert c.get("/api/agents", headers=bad).status_code == 401
        assert c.get("/api/whoami", headers=bad).json()["trusted"] is False
        # no header (e.g. direct local request) -> passcode required
        assert c.get("/api/agents").status_code == 401


def test_tailscale_header_ignored_unless_via_loopback(ctx):
    ctx.app.state.settings.trusted_tailscale_logins = "owner@example.com"
    hdr = {"Host": "hub.example.ts.net", "Tailscale-User-Login": "owner@example.com"}
    with _client_from(ctx, "100.64.0.1") as c:  # direct, not through serve
        assert c.get("/api/agents", headers=hdr).status_code == 401
        assert c.get("/api/whoami", headers=hdr).json() == {"tailscale_user": None, "trusted": False}


def test_tailscale_trust_disabled_by_default(ctx):
    with _client_from(ctx, "127.0.0.1") as c:
        r = c.get("/api/agents", headers={"Host": "hub.example.ts.net", "Tailscale-User-Login": "owner@example.com"})
        assert r.status_code == 401


@pytest.mark.parametrize(("public_url", "host", "trusted"), [
    ("", "hub.example.ts.net:443", True),
    ("", "ts.net", False),
    ("", "hub.example.ts.net.example.com", False),
    ("", "localhost:8000", False),
    ("", "127.0.0.1", False),
    ("http://localhost:8000", "localhost:8000", False),
    ("https://hub.example.org", "HUB.EXAMPLE.ORG:443", True),
    ("https://hub.example.org", "hub.example.ts.net", False),
])
def test_tailscale_header_requires_expected_host(ctx, public_url, host, trusted):
    ctx.app.state.settings.public_base_url = public_url
    ctx.app.state.settings.trusted_tailscale_logins = "owner@example.com"
    with _client_from(ctx, "127.0.0.1") as client:
        response = client.get("/api/whoami", headers={"Host": host, "Tailscale-User-Login": "owner@example.com"})
    assert response.json() == {"tailscale_user": "owner@example.com" if trusted else None, "trusted": trusted}


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "cross-site"},
    {"Origin": "https://other.example"},
    {"Origin": "http://testserver:8000"},
    {"Origin": "null"},
])
def test_unsafe_api_methods_reject_cross_site_requests(ctx, method, headers):
    response = ctx.client.request(method, "/api/agents/fake/pause", headers=H | headers)
    assert response.status_code == 403


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}])
def test_api_accepts_same_origin_and_non_browser_posts(ctx, headers):
    assert ctx.client.post("/api/agents/fake/pause", headers=H | headers).status_code == 200


def test_frame_denial_headers_cover_shell_api_and_errors(ctx, monkeypatch):
    def broken(plugin):
        raise RuntimeError("test")

    monkeypatch.setattr(ctx.app.state.guard, "counters", broken)
    client = TestClient(ctx.app, raise_server_exceptions=False)
    responses = [
        client.get("/"), client.get("/api/agents"), client.get("/api/health"),
        client.get("/api/agents", headers=H),
        client.post("/api/agents/fake/pause", headers={"Sec-Fetch-Site": "cross-site"}),
    ]
    assert [r.status_code for r in responses] == [200, 401, 200, 500, 403]
    for response in responses:
        assert response.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
        assert response.headers["X-Frame-Options"] == "DENY"


def test_briefs_and_today_require_auth(ctx):
    assert ctx.client.get("/api/briefs").status_code == 401
    assert ctx.client.post("/api/briefs/1/read").status_code == 401
    assert ctx.client.get("/api/today").status_code == 401


def test_briefs_listing_read_and_today(ctx):
    from hub.core.db import Brief

    now = datetime(2026, 11, 30, 8, tzinfo=timezone.utc)
    with session() as s:
        for agent, title, created in [
            ("hermes", "Newest", now),
            ("fake", "Other brief", now - timedelta(hours=1)),
            ("hermes", "Older", now - timedelta(days=1)),
        ]:
            s.add(Brief(agent=agent, kind="daily", title=title, summary="Summary", body="## Body",
                        created_at=created))
        s.commit()
    pending = add_approval()
    add_approval(status=ApprovalStatus.executed)
    briefs = ctx.client.get("/api/briefs", headers=H).json()
    assert [brief["title"] for brief in briefs] == ["Newest", "Other brief", "Older"]
    assert ctx.client.get("/api/briefs?agent=hermes&limit=1", headers=H).json() == briefs[:1]
    assert briefs[0]["created_at"] == now.isoformat()
    path = f"/api/briefs/{briefs[0]['id']}/read"
    read = ctx.client.post(path, headers=H).json()
    assert read["read_at"] and ctx.client.post(path, headers=H).json() == read
    assert ctx.client.post("/api/briefs/999/read", headers=H).status_code == 404
    today = ctx.client.get("/api/today", headers=H).json()
    assert today["briefs"] == [read, briefs[1]]
    assert [approval["id"] for approval in today["pending"]] == [pending]


def test_events_stream_includes_briefs(ctx, monkeypatch):
    async def events():
        yield "brief", {"id": 1, "agent": "hermes", "title": "Morning brief", "summary": "Markets"}

    monkeypatch.setattr(ctx.bus, "subscribe", events)
    response = ctx.client.get("/api/events", headers=H)
    assert response.status_code == 200
    assert "event: brief" in response.text
    assert '"agent": "hermes"' in response.text


def test_chat_keeps_running_after_client_leaves(ctx, monkeypatch):
    """An iPhone drops the stream when the app is backgrounded; the work must finish anyway."""
    import threading

    finished = threading.Event()
    pushed = []

    async def slow_chat(message):
        yield "status", {"text": "Working…"}
        await asyncio.sleep(0.3)
        finished.set()
        yield "done", {"text": "Found 3 offers."}

    async def fake_push(title, body, url="/"):
        pushed.append((title, body))

    monkeypatch.setattr(ctx.plugin, "chat", slow_chat, raising=False)
    monkeypatch.setattr("hub.api.notifier.push", fake_push)
    with ctx.client.stream("POST", "/api/chat", headers=H, json={"agent": "fake", "message": "hi"}) as r:
        for line in r.iter_lines():
            if line.startswith("event: status"):
                break  # leave after the first event, like backgrounding the app
    assert finished.wait(3), "chat was cancelled when the client left"
    deadline = time.monotonic() + 2
    while not pushed and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pushed and pushed[0][0].endswith(" replied") and pushed[0][1] == "Found 3 offers."
