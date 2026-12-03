"""FastAPI app: HTTP API for the hub's React PWA."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timezone
from enum import StrEnum
from hashlib import sha256
from ipaddress import ip_address
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy import func
from sqlmodel import Session
from sse_starlette.sse import EventSourceResponse

from hub.agents.kairos.history import current_prices, history_text
from hub.agents.kairos.plugin import kairos_chat_id
from hub.agents.linkedin.linkedin_api import LinkedInAPI
from hub.agents.odysseus import demos, history as odysseus_history, opportunities
from hub.agents.odysseus.builder import restart_when_idle
from hub.agents.odysseus.plugin import OdysseusBusy, OdysseusPlugin
from hub.agents.odysseus.store import OdysseusBuild, OdysseusOpportunity, OdysseusRun, ResearchMode
from hub.config import REPO_ROOT, Settings, get_settings
from hub.core.db import (
    Action,
    AgentSetting,
    Approval,
    ApprovalStatus,
    Brief,
    ChatMessage,
    PushSubscription,
    begin_immediate,
    get_engine,
    select,
    session,
    utcnow,
)
from hub.core.executor import ApprovalExecutionError
from hub.core.notify import notifier
from hub.core.plugin import Plugin, Registry, chat_data_dir, sdk_chat_session
from hub.core.plugin import registry as global_registry

log = logging.getLogger("hub.api")

OAUTH_STATE_TTL_S = 600


class OdysseusRunRequest(BaseModel):
    mode: ResearchMode


# ---- helpers ---------------------------------------------------------------
def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:  # SQLite hands back naive UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _ser(row: Any) -> dict[str, Any]:
    out = {}
    for k, v in row.model_dump().items():
        if isinstance(v, datetime):
            v = _iso(v)
        elif isinstance(v, StrEnum):
            v = v.value
        out[k] = v
    if isinstance(row, Approval):
        out["payload_hash"] = _payload_hash(row.payload)
    return current_prices(out) if isinstance(row, Brief) else out


def _payload_hash(payload: dict) -> str:
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _check_payload_hash(approval: Approval, supplied: str | None, *, required: bool = False) -> None:
    if (required or supplied is not None) and supplied != _payload_hash(approval.payload):
        raise HTTPException(409, "Approval payload changed or the review version is missing. Refresh and review it again.")


def _sse(event: str, data: dict) -> dict[str, str]:
    return {"event": event, "data": json.dumps(data)}


def _plugin(request: Request, name: str) -> Plugin:
    try:
        return request.app.state.registry.get(name)
    except KeyError:
        raise HTTPException(404, f"unknown agent: {name}") from None


def _bearer(request: Request) -> str:
    h = request.headers.get("authorization", "")
    return h[7:] if h.lower().startswith("bearer ") else ""


def _token_ok(request: Request, token: str) -> bool:
    expected = request.app.state.settings.app_passcode
    if token and expected in {"", "change-me"}:
        raise HTTPException(403, "Passcode login is disabled until APP_PASSCODE is configured.")
    return bool(token) and secrets.compare_digest(token.encode(), expected.encode())


_LOOPBACK = {"127.0.0.1", "::1"}


def _tailscale_user(request: Request) -> str | None:
    """The verified Tailscale login of a request proxied by `tailscale serve`.

    Serve listens on the tailnet and forwards to 127.0.0.1, adding
    Tailscale-User-Login for the visiting tailnet user (and stripping any
    copy the client sent). Only trusted when the request reaches us over
    loopback, i.e. through serve on this Mac.
    """
    if request.client is None or request.client.host not in _LOOPBACK:
        return None
    authority = request.headers.get("host", "")
    if any(char in authority for char in "/\\@?#"):
        return None
    public_url = request.app.state.settings.public_base_url
    try:
        host_header = urlsplit(f"//{authority}")
        host = host_header.hostname
        expected_host = urlsplit(public_url).hostname
        # Accessing port also rejects malformed authorities with non-numeric ports.
        _ = host_header.port
    except ValueError:
        return None
    if not host or host.rstrip(".") == "localhost":
        return None
    with suppress(ValueError):
        if ip_address(host.rstrip(".")).is_loopback:
            return None
    if (public_url and host != expected_host) or (not public_url and not host.endswith(".ts.net")):
        return None
    login = request.headers.get("tailscale-user-login", "").strip().lower()
    return login or None


def _tailscale_ok(request: Request) -> bool:
    trusted = {
        x.strip().lower()
        for x in request.app.state.settings.trusted_tailscale_logins.split(",")
        if x.strip()
    }
    user = _tailscale_user(request)
    return bool(user) and user in trusted


async def require_auth(request: Request) -> None:
    if not (_tailscale_ok(request) or _token_ok(request, _bearer(request))):
        raise HTTPException(401, "invalid or missing bearer token")


async def require_auth_or_query(request: Request, token: str = Query("")) -> None:
    if not (
        _tailscale_ok(request) or _token_ok(request, _bearer(request)) or _token_ok(request, token)
    ):
        raise HTTPException(401, "invalid or missing token")


class ApprovalDecision(BaseModel):
    decision: Literal["approve", "reject", "edit"]
    payload: dict[str, Any] | None = None
    instruction: str | None = None
    payload_hash: str | None = None


class CanvasTokenBody(BaseModel):
    token: str
    expires_on: date | None = None


class ChatRequest(BaseModel):
    agent: str
    message: str
    chat_id: UUID | None = None


class PushKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscribeBody(BaseModel):
    endpoint: str
    keys: PushKeys


# ---- app factory -------------------------------------------------------------
def create_app(
    start_background: bool = True,
    registry: Registry | None = None,
    settings: Settings | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    injected_registry = registry is not None
    reg = registry if registry is not None else global_registry

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        tasks: list[asyncio.Task] = []
        if start_background:
            from hub.core.executor import Executor
            from hub.core.guard import Guard
            from hub.core.scheduler import Scheduler

            get_engine()
            settings.data_dir.mkdir(parents=True, exist_ok=True)
            if not injected_registry:
                from hub.agents import load_plugins

                load_plugins(reg)
            for plugin in reg.all():
                try:
                    await plugin.startup()
                except Exception:
                    log.exception("plugin %s failed to start", plugin.name)
            guard = Guard()
            app.state.guard = guard
            app.state.executor = Executor(guard, notifier, settings.dry_run)
            app.state.scheduler = Scheduler(reg, settings)
            tasks.append(asyncio.create_task(app.state.scheduler.run_forever()))
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with suppress(asyncio.CancelledError, Exception):
                    await t
            background = list(app.state.bg_tasks)
            for t in background:
                t.cancel()
            await asyncio.gather(*background, return_exceptions=True)
            if start_background:
                for plugin in reg.all():
                    try:
                        await plugin.shutdown()
                    except Exception:
                        log.exception("plugin %s failed to shut down", plugin.name)

    app = FastAPI(title="Agent hub", lifespan=lifespan)
    app.state.settings = settings
    app.state.registry = reg
    app.state.notifier = notifier
    app.state.guard = None
    app.state.executor = None
    app.state.scheduler = None
    app.state.bg_tasks = set()
    app.state.odysseus_restart_task = None
    code_merge_lock = asyncio.Lock()
    app.state.oauth_states = {}  # state -> monotonic expiry
    app.state.linkedin_api_factory = LinkedInAPI

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    frame_headers = {"Content-Security-Policy": "frame-ancestors 'none'", "X-Frame-Options": "DENY"}

    @app.exception_handler(500)
    async def internal_error(request: Request, exc: Exception):
        return PlainTextResponse("Internal Server Error", status_code=500, headers=frame_headers)

    @app.middleware("http")
    async def browser_security(request: Request, call_next):
        cross_site = False
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.scope["path"].startswith("/api/"):
            cross_site = request.headers.get("sec-fetch-site", "").lower() == "cross-site"
            if (origin := request.headers.get("origin")) is not None:
                try:
                    parsed = urlsplit(origin)
                    same_host = (
                        parsed.scheme in {"http", "https"} and bool(parsed.netloc)
                        and parsed.netloc.lower() == request.headers.get("host", "").lower()
                    )
                except ValueError:
                    same_host = False
                cross_site = cross_site or not same_host
        if cross_site:
            response = JSONResponse({"detail": "Cross-site API requests are forbidden."}, status_code=403)
        else:
            response = await call_next(request)
        response.headers.append("Content-Security-Policy", frame_headers["Content-Security-Policy"])
        response.headers["X-Frame-Options"] = frame_headers["X-Frame-Options"]
        return response

    auth = [Depends(require_auth)]

    # ---- health ---------------------------------------------------------
    @app.get("/api/health")
    async def health():
        return {"ok": True, "dry_run": settings.dry_run}

    @app.get("/api/whoami")
    async def whoami(request: Request):
        """Lets the app skip the passcode screen for trusted Tailscale users."""
        return {"tailscale_user": _tailscale_user(request), "trusted": _tailscale_ok(request)}

    # ---- agents ---------------------------------------------------------
    @app.get("/api/agents", dependencies=auth)
    async def list_agents(request: Request):
        out = []
        guard, scheduler = request.app.state.guard, request.app.state.scheduler
        for plugin in request.app.state.registry.all():
            with session() as s:
                setting = s.get(AgentSetting, plugin.name)
                paused = bool(setting and setting.paused)
            upcoming = scheduler.upcoming(plugin.name) if scheduler else []
            try:
                status = await plugin.status()
            except Exception as exc:  # noqa: BLE001
                status = {"error": str(exc)}
            out.append(
                {
                    "name": plugin.name,
                    "title": plugin.title,
                    "job": plugin.job,
                    "tagline": plugin.tagline,
                    "paused": paused,
                    "counters": guard.counters(plugin) if guard else {},
                    "next_runs": [_iso(r.run_at) for r in upcoming],
                    "next_runs_detail": [
                        {"at": _iso(r.run_at), "job": getattr(r, "job", "")} for r in upcoming
                    ],
                    "status": status,
                }
            )
        return out

    def _set_paused(name: str, paused: bool) -> None:
        with session() as s:
            row = s.get(AgentSetting, name) or AgentSetting(agent=name)
            row.paused = paused
            row.updated_at = utcnow()
            s.add(row)
            s.commit()

    @app.post("/api/agents/{name}/pause", dependencies=auth)
    async def pause(name: str, request: Request):
        _plugin(request, name)
        _set_paused(name, True)
        return {"ok": True}

    @app.post("/api/agents/{name}/resume", dependencies=auth)
    async def resume(name: str, request: Request):
        _plugin(request, name)
        _set_paused(name, False)
        return {"ok": True}

    @app.post("/api/agents/{name}/run-now", dependencies=auth)
    async def run_now(name: str, request: Request):
        if name == "odysseus":
            return {"ok": True, "run_id": await _start_odysseus(request, "normal")}
        plugin = _plugin(request, name)
        jobs = plugin.scheduled_jobs()
        if not jobs:
            raise HTTPException(400, f"{name} has no scheduled jobs")
        job = jobs[0]
        bus = request.app.state.notifier

        async def runner() -> None:
            bus.publish("run", {"agent": name, "job": job.name, "state": "start"})
            try:
                await job.run()
                bus.publish("run", {"agent": name, "job": job.name, "state": "finish"})
            except Exception as exc:  # noqa: BLE001
                log.exception("run-now %s/%s failed", name, job.name)
                bus.publish(
                    "run", {"agent": name, "job": job.name, "state": "error", "error": str(exc)}
                )

        task = asyncio.create_task(runner())
        request.app.state.bg_tasks.add(task)
        task.add_done_callback(request.app.state.bg_tasks.discard)
        return {"ok": True}

    # ---- settings -------------------------------------------------------
    @app.get("/api/agents/{name}/settings", dependencies=auth)
    async def get_agent_settings(name: str, request: Request):
        plugin = _plugin(request, name)
        schema = plugin.settings_schema
        with session() as s:
            row = s.get(AgentSetting, name)
            stored = dict(row.data) if row and row.data else {}
        try:
            data = schema(**stored).model_dump(mode="json")
        except ValidationError:
            data = schema().model_dump(mode="json")
        return {"schema": schema.model_json_schema(), "data": data}

    @app.put("/api/agents/{name}/settings", dependencies=auth)
    async def put_agent_settings(name: str, request: Request, body: dict[str, Any] = Body(...)):
        plugin = _plugin(request, name)
        try:
            validated = plugin.settings_schema(**body)
            await plugin.validate_settings(validated)
        except ValidationError as exc:
            raise HTTPException(422, json.loads(exc.json())) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        data = validated.model_dump(mode="json")
        with session() as s:
            row = s.get(AgentSetting, name) or AgentSetting(agent=name)
            row.data = data
            row.updated_at = utcnow()
            s.add(row)
            s.commit()
        return {"schema": plugin.settings_schema.model_json_schema(), "data": data}

    @app.get("/api/hermes/quotes", dependencies=auth)
    async def hermes_quotes(request: Request):
        from hub.agents.hermes import HermesPlugin

        plugin = _plugin(request, "hermes")
        if not isinstance(plugin, HermesPlugin):
            raise HTTPException(404, "Hermes quotes unavailable")
        return await plugin.quotes()

    @app.get("/api/athena/canvas-token", dependencies=auth)
    async def canvas_token_info(request: Request):
        from hub.agents.athena.token_store import token_info

        _plugin(request, "athena")
        return token_info()

    @app.put("/api/athena/canvas-token", dependencies=auth)
    async def save_canvas_token(request: Request, body: CanvasTokenBody):
        """Check a new Canvas token against Canvas, then store it. Never echoes the token."""
        import httpx

        from hub.agents.athena.canvas import CanvasClient
        from hub.agents.athena.token_store import save_token

        plugin = _plugin(request, "athena")
        token = body.token.strip()
        if not settings.canvas_base_url.strip():
            raise HTTPException(400, "Set CANVAS_BASE_URL in hub/.env before adding a token.")
        try:
            async with CanvasClient(settings.canvas_base_url, token) as canvas:
                user = await canvas.get("/api/v1/users/self")
        except ValueError:
            raise HTTPException(400, "That doesn't look like a Canvas token.") from None
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                try:
                    message = exc.response.json()["errors"][0]["message"]
                except (ValueError, KeyError, IndexError, TypeError):
                    message = "Canvas refused the token."
                raise HTTPException(400, f"Canvas refused it: {message}") from None
            raise HTTPException(502, f"Canvas answered HTTP {exc.response.status_code}.") from None
        except httpx.HTTPError:
            raise HTTPException(502, "Could not reach Canvas.") from None
        info = save_token(token, body.expires_on)
        if reset := getattr(plugin, "reset_status", None):
            reset()
        return {**info, "canvas_user": user.get("short_name") or user.get("name") or ""}

    @app.get("/api/briefs", dependencies=auth)
    async def list_briefs(agent: str = "", limit: int = Query(20, ge=1, le=200)):
        with session() as s:
            query = select(Brief).order_by(Brief.created_at.desc(), Brief.id.desc()).limit(limit)
            if agent:
                query = query.where(Brief.agent == agent)
            return [_ser(brief) for brief in s.exec(query).all()]

    @app.post("/api/briefs/{brief_id}/read", dependencies=auth)
    async def read_brief(brief_id: int):
        with session() as s:
            brief = s.get(Brief, brief_id)
            if brief is None:
                raise HTTPException(404, "brief not found")
            if brief.read_at is None:
                brief.read_at = utcnow()
                s.commit()
                s.refresh(brief)
            return _ser(brief)

    @app.get("/api/today", dependencies=auth)
    async def today():
        ranked = select(
            Brief.id,
            func.row_number().over(
                partition_by=Brief.agent, order_by=(Brief.created_at.desc(), Brief.id.desc())
            ).label("rank"),
        ).subquery()
        with session() as s:
            briefs = s.exec(
                select(Brief).join(ranked, ranked.c.id == Brief.id)
                .where(ranked.c.rank == 1).order_by(Brief.created_at.desc(), Brief.id.desc())
            ).all()
            pending = s.exec(
                select(Approval).where(Approval.status == ApprovalStatus.pending)
                .order_by(Approval.id.desc())
            ).all()
            ordered = opportunities.rank_approvals(s, list(pending))
            return {"briefs": [_ser(brief) for brief in briefs], "pending": [_ser(approval) for approval in ordered]}

    # ---- chat -----------------------------------------------------------
    @app.post("/api/chat", dependencies=auth)
    async def chat(body: ChatRequest, request: Request):
        plugin = _plugin(request, body.agent)

        # The chat runs as a background task so it survives the client leaving (an iPhone
        # drops the connection as soon as the app is backgrounded). The stream only relays
        # events; the plug-in saves the reply, and the owner gets a push if nobody listened.
        queue: asyncio.Queue[tuple[str, dict] | None] = asyncio.Queue()
        listening = {"open": True}

        async def worker() -> None:
            chat_data_dir.set(settings.data_dir)
            kairos_chat_id.set(body.chat_id)
            final = ""
            try:
                async for item in plugin.chat(body.message):
                    if item[0] == "done":
                        final = str(item[1].get("text", ""))
                    queue.put_nowait(item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("chat failed")
                queue.put_nowait(("error", {"message": str(exc)}))
            finally:
                queue.put_nowait(None)
            # Kairos announces finished searches itself (publish_brief pushes).
            if final and not listening["open"] and body.agent != "kairos":
                with suppress(Exception):
                    await notifier.push(f"{plugin.title} replied", " ".join(final.split())[:160])

        task = asyncio.create_task(worker())
        request.app.state.bg_tasks.add(task)
        task.add_done_callback(request.app.state.bg_tasks.discard)

        async def gen() -> AsyncIterator[dict[str, str]]:
            try:
                while (item := await queue.get()) is not None:
                    yield _sse(*item)
            finally:
                listening["open"] = False

        return EventSourceResponse(gen())

    @app.get("/api/chat/history", dependencies=auth)
    async def chat_history(request: Request, agent: str):
        _plugin(request, agent)
        if settings.llm_provider == "codex" or agent in {"hermes", "athena", "kairos", "odysseus"}:
            with session() as db:
                messages = db.exec(
                    select(ChatMessage).where(ChatMessage.agent == agent).order_by(ChatMessage.id)
                ).all()
                return [{"role": item.role,
                         "text": history_text(item.role, item.text) if agent == "kairos" else item.text}
                        for item in messages]
        chat_session = sdk_chat_session(agent, settings.data_dir)
        try:
            items = await chat_session.get_items()
        finally:
            with suppress(Exception):
                chat_session.close()
        out = []
        for it in items:
            role = it.get("role") if isinstance(it, dict) else None
            if role not in ("user", "assistant"):
                continue
            content = it.get("content")
            if isinstance(content, list):
                text = "".join(
                    p.get("text", "") for p in content if isinstance(p, dict) and p.get("text")
                )
            else:
                text = content or ""
            if text:
                out.append({"role": role, "text": text})
        return out

    async def _start_odysseus(request: Request, mode: ResearchMode) -> int:
        plugin = _plugin(request, "odysseus")
        try:
            run_id, task = await plugin.start_manual(mode, bus=request.app.state.notifier)
        except OdysseusBusy:
            raise HTTPException(409, "Odysseus is already running") from None
        request.app.state.bg_tasks.add(task)
        task.add_done_callback(request.app.state.bg_tasks.discard)
        return run_id

    @app.post("/api/odysseus/run", dependencies=auth, status_code=202)
    async def start_odysseus(body: OdysseusRunRequest, request: Request):
        return {"run_id": await _start_odysseus(request, body.mode)}

    @app.get("/api/odysseus/runs", dependencies=auth)
    async def list_odysseus_runs(limit: int = Query(10, ge=1, le=100)):
        with session() as db:
            rows = db.exec(select(OdysseusRun).order_by(OdysseusRun.id.desc()).limit(limit))
            return [_ser(row) for row in rows]

    @app.get("/api/odysseus/builds", dependencies=auth)
    async def list_odysseus_builds(limit: int = Query(10, ge=1, le=100)):
        fields = {"build_id", "title", "status", "reason", "started_at", "finished_at", "approval_id", "commit"}
        with session() as db:
            rows = db.exec(select(OdysseusBuild).order_by(OdysseusBuild.started_at.desc()).limit(limit))
            return [{key: value for key, value in _ser(row).items() if key in fields} for row in rows]

    @app.get("/api/odysseus/history", dependencies=auth, response_model_exclude_none=True)
    async def list_odysseus_history(
        type: odysseus_history.HistoryType = "all",
        limit: int = Query(100, ge=1, le=1000),
        before: datetime | None = None,
    ) -> list[odysseus_history.HistoryEntry]:
        """Show the latest work first. An optional cutoff selects strictly older events."""
        with session() as db:
            return odysseus_history.entries(db, type, limit, before)

    @app.get("/api/odysseus/opportunities", dependencies=auth)
    async def list_odysseus_opportunities(status: opportunities.ListStatus = "all"):
        with session() as db:
            return opportunities.list_opportunities(db, status)

    def odysseus_demo(demo_id: str, filename: str, media_type: str) -> FileResponse:
        path = demos.file_path(settings.data_dir, demo_id, filename)
        if path is not None:
            with session() as db:
                row = db.get(OdysseusOpportunity, int(demo_id))
                if row and row.payload.get("kind") == "website" and row.payload.get("demo"):
                    return FileResponse(path, media_type=media_type, headers=demos.DEMO_HEADERS)
        raise HTTPException(404, "Demo not found")

    @app.get("/api/odysseus/demos/{demo_id}/", dependencies=auth)
    async def odysseus_demo_preview(demo_id: str):
        return odysseus_demo(demo_id, "index.html", "text/html")

    @app.get("/api/odysseus/demos/{demo_id}/screenshot.png", dependencies=auth)
    async def odysseus_demo_screenshot(demo_id: str):
        return odysseus_demo(demo_id, "screenshot.png", "image/png")

    @app.post("/api/odysseus/opportunities/{opportunity_id}/outcome", dependencies=auth)
    async def record_odysseus_outcome(opportunity_id: int, body: opportunities.OutcomeEntry):
        with session() as db:
            begin_immediate(db)
            try:
                result = opportunities.record_outcome(db, opportunity_id, body)
            except opportunities.OpportunityMissing as exc:
                raise HTTPException(404, str(exc)) from exc
            except opportunities.OpportunityConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            db.commit()
            return result

    # ---- approvals ------------------------------------------------------
    @app.get("/api/approvals", dependencies=auth)
    async def list_approvals(status: str = "pending", agent: str | None = None):
        with session() as s:
            q = select(Approval).order_by(Approval.id.desc())  # type: ignore[union-attr]
            if status != "all":
                q = q.where(Approval.status == status)
            if agent:
                q = q.where(Approval.agent == agent)
            return [_ser(a) for a in opportunities.rank_approvals(s, list(s.exec(q)))]

    def _pending(db: Session, approval_id: int) -> Approval:
        approval = db.get(Approval, approval_id)
        if approval is None:
            raise HTTPException(404, "approval not found")
        if approval.status != ApprovalStatus.pending:
            raise HTTPException(409, f"approval is already {approval.status}")
        return approval

    def _save_approval(
        approval_id: int, *, pending: bool = False, payload_hash: str | None = None,
        require_hash: bool = False, **fields: Any,
    ) -> Approval:
        with session() as db:
            if pending:
                begin_immediate(db)
            approval = _pending(db, approval_id) if pending else db.get(Approval, approval_id)
            _check_payload_hash(approval, payload_hash, required=require_hash)
            for key, value in fields.items():
                setattr(approval, key, value)
            db.commit()
            db.refresh(approval)
            return approval

    async def decide_code_merge(approval_id: int, decision: str, plugin: OdysseusPlugin, request: Request):
        state = request.app.state
        async with code_merge_lock:
            with session() as db:
                approval = db.get(Approval, approval_id)
                if decision != "approve" or approval is None or approval.status != ApprovalStatus.approved:
                    approval = _pending(db, approval_id)
            if decision == "edit":
                raise HTTPException(422, "A reviewed code build cannot be edited")
            if decision == "reject":
                try:
                    await plugin.builder.reject(approval)
                except ApprovalExecutionError as exc:
                    raise HTTPException(exc.status_code, str(exc)) from exc
                with session() as db:
                    data = _ser(db.get(Approval, approval_id))
                state.notifier.publish("approval", data)
                return data

            if approval.payload.get("diff_truncated"):
                raise HTTPException(409, "Approval requires the full code diff. This diff was truncated.")
            if state.executor is None:
                raise HTTPException(503, "executor not running")
            if approval.status == ApprovalStatus.pending:
                approval = _save_approval(approval_id, pending=True, status=ApprovalStatus.approved, decided_at=utcnow())
            final = await state.executor.run_approval(plugin, approval)
            state.notifier.publish("approval", _ser(final))
            if not final.result.get("merged"):
                raise HTTPException(final.result.get("status_code", 422),
                                    final.result.get("error", "Could not merge the build"))
            if state.odysseus_restart_task is None or state.odysseus_restart_task.done():
                task = asyncio.create_task(restart_when_idle(state.bg_tasks))
                state.odysseus_restart_task = task
                state.bg_tasks.add(task)
                task.add_done_callback(state.bg_tasks.discard)
            return final.result

    @app.post("/api/approvals/{approval_id}", dependencies=auth)
    async def decide(approval_id: int, body: ApprovalDecision, request: Request):
        with session() as db:
            approval = db.get(Approval, approval_id)
            if approval is None:
                raise HTTPException(404, "approval not found")
            is_opportunity = approval.agent == "odysseus" and approval.kind == "opportunity"
            is_code_merge = approval.agent == "odysseus" and approval.kind == "code_merge"
            resuming = ((is_opportunity or is_code_merge) and body.decision == "approve"
                        and approval.status == ApprovalStatus.approved)
            if approval.status != ApprovalStatus.pending and not resuming:
                raise HTTPException(409, f"approval is already {approval.status}")
        plugin = _plugin(request, approval.agent)
        if is_code_merge:
            if not isinstance(plugin, OdysseusPlugin):
                raise HTTPException(422, "Code merge requires the Odysseus plugin")
            return await decide_code_merge(approval_id, body.decision, plugin, request)
        bus = request.app.state.notifier

        def emit(a: Approval) -> dict[str, Any]:
            data = _ser(a)
            bus.publish("approval", data)
            return data

        if body.decision == "reject":
            with session() as db:
                begin_immediate(db)
                rejected = _pending(db, approval_id)
                rejected.status = ApprovalStatus.rejected
                rejected.decided_at = utcnow()
                try:
                    if is_opportunity:
                        reason = (body.payload or {}).get("reason")
                        if reason is not None and not isinstance(reason, str):
                            raise ValueError("reason must be a string")
                        plugin.record_approval_rejection(db, rejected, reason.strip() if reason else None)
                    else:
                        plugin.record_approval_rejection(db, rejected)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
                db.commit()
                db.refresh(rejected)
                return emit(rejected)

        if body.decision == "edit":
            if approval.agent == "linkedin" and approval.kind == "chat_action":
                raise HTTPException(422, "Chat action proposals cannot be edited.")
            _check_payload_hash(approval, body.payload_hash)
            if body.payload is not None and not is_opportunity:
                new_payload = body.payload
            elif body.instruction and body.instruction.strip():
                try:
                    new_payload = await plugin.revise_approval(approval, body.instruction)
                except NotImplementedError:
                    raise HTTPException(400, "this agent cannot revise approvals") from None
                except opportunities.InvalidDraft as exc:
                    raise HTTPException(422, str(exc)) from exc
                except Exception as exc:  # noqa: BLE001
                    log.exception("revise_approval failed")
                    raise HTTPException(502, f"revise failed: {exc}") from None
            else:
                requirement = "instruction" if is_opportunity else "payload or instruction"
                raise HTTPException(422, f"edit needs {requirement}")
            if not is_opportunity:
                return emit(_save_approval(
                    approval_id, pending=True, payload_hash=body.payload_hash, payload=dict(new_payload),
                ))
            with session() as db:
                begin_immediate(db)
                edited = _pending(db, approval_id)
                if edited.payload != approval.payload:
                    raise HTTPException(409, "approval was edited during the rewrite")
                row = opportunities.for_approval(db, edited)
                edited.payload = row.payload = new_payload
                db.commit()
                db.refresh(edited)
                return emit(edited)

        # approve
        executor = request.app.state.executor
        if executor is None:
            raise HTTPException(503, "executor not running")
        if not resuming:
            approval = _save_approval(
                approval_id, pending=True, payload_hash=body.payload_hash,
                require_hash=approval.kind not in plugin.record_only_approvals,
                status=ApprovalStatus.approved, decided_at=utcnow(),
            )
            emit(approval)
        try:
            returned = await executor.run_approval(plugin, approval)
        except Exception as exc:  # noqa: BLE001
            log.exception("run_approval failed")
            returned = _save_approval(
                approval_id, status=ApprovalStatus.failed, result={"error": str(exc)}
            )
        with session() as s:
            final = s.get(Approval, approval_id) or returned
            data = _ser(final)
        bus.publish("approval", data)
        return data

    # ---- activity -------------------------------------------------------
    @app.get("/api/activity", dependencies=auth)
    async def activity(
        agent: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        before_id: int | None = None,
    ):
        with session() as s:
            q = select(Action).order_by(Action.id.desc()).limit(limit)  # type: ignore[union-attr]
            if agent:
                q = q.where(Action.agent == agent)
            if before_id is not None:
                q = q.where(Action.id < before_id)
            return [_ser(a) for a in s.exec(q).all()]

    # ---- events ---------------------------------------------------------
    @app.get("/api/events", dependencies=[Depends(require_auth_or_query)])
    async def events(request: Request):
        bus = request.app.state.notifier

        async def gen() -> AsyncIterator[dict[str, str]]:
            async for event, data in bus.subscribe():
                yield _sse(event, data)

        return EventSourceResponse(gen(), ping=20)

    # ---- push -----------------------------------------------------------
    @app.get("/api/push/vapid-public-key", dependencies=auth)
    async def vapid_key():
        key = settings.vapid_public_key
        return {"public_key": key, "publicKey": key}

    @app.post("/api/push/subscribe", dependencies=auth)
    async def push_subscribe(body: PushSubscribeBody):
        keys_json = json.dumps(body.keys.model_dump())
        with session() as s:
            row = s.exec(
                select(PushSubscription).where(PushSubscription.endpoint == body.endpoint)
            ).first()
            if row:
                row.keys_json = keys_json
            else:
                row = PushSubscription(endpoint=body.endpoint, keys_json=keys_json)
            s.add(row)
            s.commit()
        return {"ok": True}

    # ---- LinkedIn OAuth -------------------------------------------------
    @app.get("/api/linkedin/oauth/start", dependencies=[Depends(require_auth_or_query)])
    async def oauth_start(request: Request):
        if not settings.linkedin_client_id:
            raise HTTPException(400, "LINKEDIN_CLIENT_ID is not configured")
        states: dict[str, float] = request.app.state.oauth_states
        now = time.monotonic()
        for k in [k for k, exp in states.items() if exp < now]:
            del states[k]
        state = secrets.token_urlsafe(24)
        states[state] = now + OAUTH_STATE_TTL_S
        url = request.app.state.linkedin_api_factory().authorize_url(state)
        return RedirectResponse(url, status_code=302)

    @app.get("/api/linkedin/oauth/callback")
    async def oauth_callback(
        request: Request,
        state: str = "",
        code: str = "",
        error: str = "",
    ):
        states: dict[str, float] = request.app.state.oauth_states
        expiry = states.pop(state, None) if state else None
        if expiry is None or expiry < time.monotonic():
            raise HTTPException(400, "invalid or expired OAuth state")
        if error or not code:
            return RedirectResponse("/#/settings?linkedin=error", status_code=302)
        try:
            await request.app.state.linkedin_api_factory().exchange_code(code)
        except Exception:
            log.exception("LinkedIn code exchange failed")
            return RedirectResponse("/#/settings?linkedin=error", status_code=302)
        request.app.state.notifier.publish("alert", {"message": "LinkedIn connected"})
        return RedirectResponse("/#/settings?linkedin=connected", status_code=302)

    # ---- static SPA (registered last) -------------------------------------
    dist = REPO_ROOT / "app" / "dist"
    if dist.is_dir():
        dist_root = dist.resolve()

        @app.get("/{full_path:path}", include_in_schema=False)
        async def spa(full_path: str):
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(404, "not found")
            candidate = (dist_root / full_path).resolve()
            # Hashed assets never change; the shell, service worker and manifest must be
            # re-checked every time or an installed iPhone app keeps running an old build.
            fresh = {"Cache-Control": "no-cache"}
            if full_path and candidate.is_file() and candidate.is_relative_to(dist_root):
                if full_path.startswith("assets/"):
                    return FileResponse(candidate, headers={"Cache-Control": "public, max-age=31536000, immutable"})
                return FileResponse(candidate, headers=fresh)
            return FileResponse(dist_root / "index.html", headers=fresh)
    else:

        @app.get("/", include_in_schema=False)
        async def no_app():
            return PlainTextResponse(
                "Hub API is running, but the app isn't built yet. "
                "Run `npm run build` in the app/ directory."
            )

    return app


__all__ = ["create_app"]
