"""Run Codex CLI with the owner's ChatGPT login and record subscription usage."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from jsonschema import ValidationError, validate
from sqlalchemy import func

from hub.config import Settings, get_settings
from hub.core.db import CodexRun, select, session, utcnow

logger = logging.getLogger(__name__)
_spawn = asyncio.create_subprocess_exec
_USAGE_LIMIT = re.compile(
    r"\busage[ _-]*limit(?:[ _-]*(?:reached|exceeded))?\b"
    r"|\b(?:usageLimitReached|insufficient_quota)\b",
    re.IGNORECASE,
)


@dataclass
class CodexResult:
    output: dict
    thread_id: str | None
    usage: dict
    rate_limits: dict | None
    tool_calls: list[str]


class CodexError(Exception):
    pass


class CodexUsageLimitError(CodexError):
    pass


def _command(
    settings: Settings,
    schema_path: Path,
    output_path: Path,
    prompt: str,
    effort: str | None,
    mcp_tools: list[str] | None,
    resume_thread: str | None,
    search: bool = False,
    ephemeral: bool = False,
    allow_shell: bool = True,
) -> list[str]:
    args = [settings.codex_bin]
    if search:
        args.append("--search")
    args.extend([
        "exec", "--json", "--ignore-user-config", "--ignore-rules",
        "--skip-git-repo-check", "-s", "read-only",
    ])
    if ephemeral:
        args.append("--ephemeral")
    overrides = {
        "model": settings.codex_model,
        "model_reasoning_effort": effort or settings.codex_effort,
        "approval_policy": "never",
    }
    if not allow_shell:
        overrides.update({"features.shell_tool": False, "features.unified_exec": False})
        if not search:
            overrides["web_search"] = "disabled"
    if mcp_tools == [] or (mcp_tools and settings.linkedin_mcp_dir is None):
        overrides["mcp_servers"] = {}
    elif mcp_tools:
        overrides.update({
            "mcp_servers.linkedin.command": "uv",
            "mcp_servers.linkedin.args": [
                "run", "--directory", str(settings.linkedin_mcp_dir.expanduser().resolve()),
                "mcp-server-linkedin",
            ],
            "mcp_servers.linkedin.env.PYTHONPATH": str(settings.linkedin_mcp_dir.expanduser().resolve()),
            "mcp_servers.linkedin.enabled_tools": mcp_tools,
            "mcp_servers.linkedin.startup_timeout_sec": 120,
            "mcp_servers.linkedin.tool_timeout_sec": 180,
        })
    for key, value in overrides.items():
        args.extend(["-c", f"{key}={json.dumps(value, ensure_ascii=False)}"])
    args.extend(["--output-schema", str(schema_path), "-o", str(output_path)])
    if resume_thread:
        args.extend(["resume", "--", resume_thread])
    return [*args, prompt]


def _nested_limits(value: object) -> Iterator[dict]:
    if isinstance(value, dict):
        limits = value.get("rate_limits")
        if isinstance(limits, dict) and limits.get("limit_id") in (None, "codex"):
            yield limits
        for child in value.values():
            yield from _nested_limits(child)
    elif isinstance(value, list):
        for child in value:
            yield from _nested_limits(child)


def _sessions_root() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser() / "sessions"


def _read_rollout(root: Path, thread_id: str) -> dict | None:
    if not re.fullmatch(r"[\w-]+", thread_id):
        return None
    latest = None
    for path in sorted(root.glob(f"*/*/*/rollout-*-{thread_id}.jsonl")):
        try:
            with path.open(encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    for limits in _nested_limits(event):
                        latest = limits
        except OSError:
            logger.debug("Could not read Codex rollout %s", path, exc_info=True)
    return latest


async def _rollout_limits(thread_id: str | None) -> dict | None:
    if not thread_id:
        return None
    for delay in (0, 0.05, 0.15, 0.3):
        if delay:
            await asyncio.sleep(delay)
        limits = await asyncio.to_thread(_read_rollout, _sessions_root(), thread_id)
        if limits is not None:
            return limits
    return None


def _window(limits: dict | None, name: str) -> dict:
    window = (limits or {}).get(name)
    return window if isinstance(window, dict) else {}


def _record(result: CodexResult, label: str, error: str, duration: float) -> None:
    primary = _window(result.rate_limits, "primary")
    secondary = _window(result.rate_limits, "secondary")
    with session() as db:
        db.add(CodexRun(
            agent=label.partition(":")[0],
            label=label,
            thread_id=result.thread_id,
            input_tokens=result.usage.get("input_tokens", 0),
            cached_input_tokens=result.usage.get("cached_input_tokens", 0),
            output_tokens=result.usage.get("output_tokens", 0),
            primary_used_percent=primary.get("used_percent"),
            secondary_used_percent=secondary.get("used_percent"),
            primary_resets_at=primary.get("resets_at"),
            secondary_resets_at=secondary.get("resets_at"),
            plan_type=(result.rate_limits or {}).get("plan_type"),
            ok=not error,
            error=error,
            duration_s=duration,
        ))
        db.commit()


async def _collect_events(
    process: asyncio.subprocess.Process,
    result: CodexResult,
    errors: list[str],
    on_event: Callable[[dict], None] | None,
) -> bool:
    seen_tools = set()
    started_tools: Counter[str] = Counter()
    failed = False
    async for line in process.stdout:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type == "thread.started" and isinstance(event.get("thread_id"), str):
            result.thread_id = event["thread_id"]
        if event_type == "turn.completed" and isinstance(event.get("usage"), dict):
            result.usage = {
                key: value for key, value in event["usage"].items() if type(value) is int
            }
        if event_type in ("error", "turn.failed"):
            errors.append(json.dumps(event))
            failed |= event_type == "turn.failed"
        item = event.get("item")
        if event_type in ("item.started", "item.completed") and isinstance(item, dict):
            tool, item_id = item.get("tool"), item.get("id")
            if item.get("type") == "mcp_tool_call" and isinstance(tool, str):
                if isinstance(item_id, str):
                    if item_id not in seen_tools:
                        result.tool_calls.append(tool)
                        seen_tools.add(item_id)
                elif event_type == "item.started":
                    result.tool_calls.append(tool)
                    started_tools[tool] += 1
                elif started_tools[tool]:
                    started_tools[tool] -= 1
                else:
                    result.tool_calls.append(tool)
        if on_event:
            on_event(event)
    return failed


async def _collect_stderr(process: asyncio.subprocess.Process, tail: bytearray) -> None:
    while chunk := await process.stderr.read(4096):
        tail.extend(chunk)
        del tail[:-8192]


async def _stop(process: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError):
        # Codex can have an MCP child holding the same pipes open.
        if os.name == "posix" and getattr(process, "pid", None) is not None:
            os.killpg(process.pid, signal.SIGKILL)
        elif process.returncode is None:
            process.kill()
    await process.wait()


async def run_codex(
    prompt: str,
    schema: dict,
    *,
    label: str,
    effort: str | None = None,
    mcp_tools: list[str] | None = None,
    resume_thread: str | None = None,
    on_event: Callable[[dict], None] | None = None,
    timeout_s: float | None = None,
    search: bool = False,
    ephemeral: bool = False,
    allow_shell: bool = True,
    tag_prompt: bool = True,
) -> CodexResult:
    settings = get_settings()
    timeout = settings.codex_timeout_s if timeout_s is None else timeout_s
    started = time.monotonic()
    result = CodexResult({}, resume_thread, {}, None, [])
    error = ""
    try:
        work = (settings.data_dir / "codex_work").resolve()
        work.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="run-", dir=work) as temp:
            schema_path, output_path = Path(temp) / "schema.json", Path(temp) / "last.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            args = _command(
                settings, schema_path, output_path, f"[agent-hub:{label}]\n{prompt}" if tag_prompt else prompt,
                effort, mcp_tools, resume_thread, search, ephemeral, allow_shell,
            )
            excluded = {"OPENAI_API_KEY", "CODEX_API_KEY"}
            if mcp_tools == []:
                excluded.update({"SERPAPI_API_KEY", "SERPAPI_KEY"})
            env = {k: v for k, v in os.environ.items() if k not in excluded}
            process = await _spawn(
                *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, cwd=work, env=env,
                start_new_session=os.name == "posix", limit=8 * 1024 * 1024,
            )
            errors: list[str] = []
            tail = bytearray()
            readers = (
                asyncio.create_task(_collect_events(process, result, errors, on_event)),
                asyncio.create_task(_collect_stderr(process, tail)),
            )
            try:
                async with asyncio.timeout(timeout):
                    failed, _ = await asyncio.gather(*readers)
                    await process.wait()
            except BaseException:
                for reader in readers:
                    reader.cancel()
                await _stop(process)
                await asyncio.gather(*readers, return_exceptions=True)
                raise

            stderr = tail.decode(errors="replace").strip()
            diagnostics = "\n".join([*errors, stderr]).strip()
            if _USAGE_LIMIT.search(diagnostics):
                raise CodexUsageLimitError(diagnostics[-2000:])
            if process.returncode or failed:
                raise CodexError(f"Codex exited with status {process.returncode}: {diagnostics[-2000:]}")
            raw = ""
            try:
                raw = output_path.read_text(encoding="utf-8")
                output = json.loads(raw)
                if not isinstance(output, dict):
                    raise ValueError("expected a JSON object")
                validate(output, schema)
            except (OSError, ValueError, ValidationError) as exc:
                message = exc.message if isinstance(exc, ValidationError) else str(exc)
                if _USAGE_LIMIT.search(raw):
                    raise CodexUsageLimitError(raw[-2000:]) from exc
                raise CodexError(f"Missing or invalid Codex output: {message}\n{stderr[-2000:]}") from exc
            result.output = output
    except TimeoutError as exc:
        error = f"Codex timed out after {timeout:g}s"
        raise CodexError(error) from exc
    except asyncio.CancelledError:
        error = "Codex run cancelled"
        raise
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        if isinstance(exc, CodexError):
            raise
        raise CodexError(error) from exc
    finally:
        duration = time.monotonic() - started
        if not ephemeral:
            result.rate_limits = await _rollout_limits(result.thread_id)
        recorded_error = "Ephemeral Codex run failed." if ephemeral and error else error
        _record(result, label, recorded_error, duration)
    return result


_GLOBAL_CACHE: dict = {"at": 0.0, "value": None}
_GLOBAL_TTL_S = 60.0
_TAIL_BYTES = 512 * 1024


def _newest_rollout_limits(root: Path) -> tuple[dict, float] | None:
    """Last rate_limits snapshot from the most recently written rollout of ANY
    Codex session (the owner's own use included), with that file's mtime."""
    try:
        days = sorted(root.glob("*/*/*"), reverse=True)[:3]  # newest day folders
        files = [f for day in days for f in day.glob("rollout-*.jsonl")]
    except OSError:
        return None
    for path in sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)[:5]:
        try:
            mtime = path.stat().st_mtime
            with path.open("rb") as stream:
                size = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, size - _TAIL_BYTES))
                lines = stream.read().decode("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if '"rate_limits"' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            found = list(_nested_limits(event))
            if found:
                return found[-1], mtime
    return None


def _global_limits() -> tuple[dict, float] | None:
    now = time.monotonic()
    if now - _GLOBAL_CACHE["at"] > _GLOBAL_TTL_S:
        _GLOBAL_CACHE["value"] = _newest_rollout_limits(_sessions_root())
        _GLOBAL_CACHE["at"] = now
    return _GLOBAL_CACHE["value"]


def _limits_view(plan_type, primary: dict, secondary: dict) -> dict:
    now = utcnow().timestamp()
    out = {"plan_type": plan_type}
    for name, window in (("primary", primary), ("secondary", secondary)):
        resets_at = window.get("resets_at")
        out[name] = {
            "used_percent": window.get("used_percent"),
            "resets_at": resets_at,
            "stale": resets_at is not None and resets_at <= now,
        }
    out["stale"] = out["primary"]["stale"]
    return out


def latest_limits() -> dict | None:
    """Newest known plan usage: the hub's own last run or, if newer, whatever
    Codex session the owner ran most recently."""
    reading = _latest_reading()
    return reading[1] if reading else None


def _latest_reading() -> tuple[float, dict] | None:
    """(timestamp, limits view) of the newest usage reading."""
    with session() as db:
        run = db.exec(
            select(CodexRun)
            .where(CodexRun.primary_used_percent.is_not(None) | CodexRun.secondary_used_percent.is_not(None))
            .order_by(CodexRun.created_at.desc(), CodexRun.id.desc())
        ).first()
    best = None
    if run is not None:
        created = run.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=utcnow().tzinfo)
        best = (created.timestamp(), _limits_view(
            run.plan_type,
            {"used_percent": run.primary_used_percent, "resets_at": run.primary_resets_at},
            {"used_percent": run.secondary_used_percent, "resets_at": run.secondary_resets_at},
        ))
    found = _global_limits()
    if found is not None:
        raw, mtime = found
        if best is None or mtime > best[0]:
            best = (mtime, _limits_view(
                raw.get("plan_type"), _window(raw, "primary"), _window(raw, "secondary")
            ))
    return best


def _thresholds() -> dict[str, int]:
    settings = get_settings()
    return {"5h": settings.codex_yield_5h_percent, "weekly": settings.codex_yield_weekly_percent}


def usage_summary(agent: str | None = None) -> dict:
    query = select(
        func.count(CodexRun.id),
        func.coalesce(func.sum(CodexRun.input_tokens), 0),
        func.coalesce(func.sum(CodexRun.cached_input_tokens), 0),
        func.coalesce(func.sum(CodexRun.output_tokens), 0),
    ).where(CodexRun.created_at >= utcnow() - timedelta(days=7))
    if agent is not None:
        query = query.where(CodexRun.agent == agent)
    with session() as db:
        runs, input_tokens, cached, output = db.exec(query).one()
    return {
        "runs_7d": runs, "tokens_7d": input_tokens + output, "input_7d": input_tokens,
        "cached_7d": cached, "output_7d": output, "limits": latest_limits(), "yield": _thresholds(),
    }


def should_yield(thresholds: dict[str, int] | None = None) -> tuple[bool, str]:
    """Scheduled work pauses at these usage percentages; an agent may pass lower ones."""
    limits = latest_limits()
    if limits:
        thresholds = thresholds or _thresholds()
        for name, window in (("5h", "primary"), ("weekly", "secondary")):
            used = limits[window]["used_percent"]
            threshold = thresholds[name]
            if not limits[window]["stale"] and used is not None and used >= threshold:
                return True, f"Codex {name} usage is {used:g}% (yield threshold {threshold}%)."
    return False, ""


_PROBE_STATE = {"at": 0.0}
PROBE_MAX_AGE_S = 1800


async def should_yield_fresh(thresholds: dict[str, int] | None = None) -> tuple[bool, str]:
    """Like should_yield, but never trusts an old reading to block work.

    The hub only learns plan usage from Codex runs. If every agent yields on an old high
    reading (e.g. after the owner reset their limits), nothing runs to refresh it. So when a
    reading older than 30 minutes would block, run one tiny probe (at most every 30 minutes)
    and decide on the fresh reading.
    """
    yielding, reason = should_yield(thresholds)
    reading = _latest_reading()
    # Only an existing, old reading is worth refreshing (no reading means nothing blocks on usage).
    if reading is None or not yielding:
        return yielding, reason
    age = time.time() - reading[0]
    if age < PROBE_MAX_AGE_S or time.time() - _PROBE_STATE["at"] < PROBE_MAX_AGE_S:
        return yielding, reason
    _PROBE_STATE["at"] = time.time()
    try:
        await run_codex(
            "Reply with ok.",
            {"type": "object", "properties": {"ok": {"type": "string"}}, "required": ["ok"], "additionalProperties": False},
            label="hub:usage-probe", effort=get_settings().codex_light_effort, allow_shell=False, mcp_tools=[],
        )
    except CodexError:
        return yielding, reason
    _GLOBAL_CACHE["at"] = 0.0
    return should_yield(thresholds)
