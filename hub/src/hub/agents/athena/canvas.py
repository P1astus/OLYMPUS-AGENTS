"""Read-only access to Canvas and normalization of its school data."""

import re
from datetime import UTC, date, datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import unquote

import httpx

from hub.core.db import utcnow


class CanvasNotConfigured(RuntimeError):
    pass


async def require_get(request: httpx.Request) -> None:
    if request.method != "GET":
        raise PermissionError("Athena HTTP clients only allow GET")


_TERM_CODE = re.compile(r"\s*\((?=[^()]*\d{4}-\d{4})[^()]*\)\s*$")


def short_course_name(name: str) -> str:
    """'Linear Algebra (2026-2027-200-DEMO1004)' -> 'Linear Algebra'."""
    return _TERM_CODE.sub("", name).strip() or name


def as_utc(value: str | datetime) -> datetime:
    value = datetime.fromisoformat(value) if isinstance(value, str) else value
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.ignored = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.ignored += 1
        if tag in {"p", "br", "div", "li", "tr"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.ignored = max(0, self.ignored - 1)
        if tag in {"p", "div", "li", "tr"}:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.ignored:
            self.parts.append(data)


def html_text(html: str) -> str:
    parser = _HTMLText()
    parser.feed(html)
    parser.close()
    return " ".join("".join(parser.parts).split())


class CanvasClient:
    def __init__(self, base_url: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None):
        if not token.strip():
            raise CanvasNotConfigured("CANVAS_TOKEN is not set in hub/.env")
        if not (token.isascii() and token.isprintable()) or any(char.isspace() for char in token):
            raise ValueError("Invalid Canvas token format")
        self._base = httpx.URL(base_url)
        if self._base.scheme not in {"http", "https"} or not self._base.host or self._base.userinfo:
            raise ValueError("Invalid Canvas base URL")
        self._client = httpx.AsyncClient(
            base_url=self._base, headers={"Authorization": f"Bearer {token}"}, timeout=20,
            event_hooks={"request": [require_get, self._check_request]}, transport=transport,
        )
        self._course_names: dict[str, str] = {}

    async def __aenter__(self):
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc):
        return await self._client.__aexit__(*exc)

    def _validate_api_url(self, url: httpx.URL) -> None:
        if (
            (url.scheme, url.host, url.port) != (self._base.scheme, self._base.host, self._base.port)
            or url.userinfo or not url.path.startswith("/api/v1/")
            or {"..", "."}.intersection(unquote(url.path).replace("\\", "/").split("/"))
        ):
            raise ValueError("Canvas requests must stay on the configured API origin")

    async def _check_request(self, request: httpx.Request) -> None:
        self._validate_api_url(request.url)

    def _api_url(self, path: str) -> httpx.URL:
        url = httpx.URL(path)
        if url.scheme or url.host or not path.startswith("/api/v1/"):
            raise ValueError("Expected a relative Canvas /api/v1/ path")
        return self._base.join(url)

    async def _get(self, url: httpx.URL, params=None) -> httpx.Response:
        # Preserve query parameters embedded in Canvas pagination links.
        response = await self._client.get(url, params=params)
        response.raise_for_status()
        return response

    async def get(self, path: str, params=None) -> list | dict:
        return (await self._get(self._api_url(path), params)).json()

    async def get_all(self, path: str, params=None) -> list[dict]:
        url = self._api_url(path)
        params = httpx.QueryParams(params).set("per_page", 100)
        items = []
        for _ in range(20):
            response = await self._get(url, params)
            page = response.json()
            if not isinstance(page, list):
                raise ValueError("Expected a Canvas list response")
            items.extend(page)
            next_link = response.links.get("next", {}).get("url")
            if not next_link:
                break
            url, params = response.url.join(next_link), None
        return items

    def _link(self, value: str | None) -> str:
        if not value:
            return ""
        url = self._base.join(value)
        if (url.scheme, url.host, url.port) == (self._base.scheme, self._base.host, self._base.port):
            return str(url) if not url.userinfo else ""
        return ""

    def _course(self, course_id, fallback=None) -> str:
        return self._course_names.get(str(course_id)) or fallback or (
            f"Course {course_id}" if course_id is not None else ""
        )

    async def courses(self) -> list[dict]:
        rows = await self.get_all("/api/v1/users/self/courses", {
            "enrollment_state": "active", "include[]": ["total_scores", "term"],
        })
        courses = []
        for row in rows:
            if not row.get("name"):
                continue
            score = next(
                (entry["computed_current_score"] for entry in row.get("enrollments", [])
                 if entry.get("computed_current_score") is not None),
                None,
            )
            courses.append({"id": row["id"], "name": short_course_name(row["name"]), "current_score": score})
        self._course_names = {str(course["id"]): course["name"] for course in courses}
        return courses

    async def upcoming(self, days: int = 7, *, now: datetime | None = None) -> list[dict]:
        start = as_utc(now or utcnow())
        end = start + timedelta(days=days)
        rows = await self.get_all("/api/v1/planner/items", {
            "start_date": start.isoformat(), "end_date": end.isoformat(),
        })
        deadlines = []
        for row in rows:
            kind = row.get("plannable_type")
            if kind not in {"assignment", "quiz", "discussion_topic", "sub_assignment"}:
                continue
            item = row.get("plannable") or {}
            submission = row.get("submissions")
            if (
                kind == "discussion_topic" and "todo_date" in item
                and not (item["todo_date"] or item.get("due_at") or item.get("assignment_id") or submission)
            ):
                continue
            # Canvas's planner date incorporates due-date overrides for this student.
            due = row.get("plannable_date") or item.get("due_at") or item.get("todo_date")
            if not due or not start <= as_utc(due) <= end:
                continue
            course_id = row.get("course_id") or item.get("course_id")
            item_id = row.get("plannable_id", item.get("id"))
            if item_id is None or not item.get("title"):
                continue
            deadlines.append({
                "id": f"{kind}:{item_id}", "title": item["title"],
                "course": self._course(course_id, row.get("context_name")),
                "due_at": as_utc(due).isoformat(), "url": self._link(row.get("html_url")),
                "submitted": bool(isinstance(submission, dict) and submission.get("submitted")),
                "points_possible": item.get("points_possible"), "type": kind,
            })
        return sorted(deadlines, key=lambda item: item["due_at"])

    async def calendar_events(self, start: date, end: date, course_ids: list[int]) -> list[dict]:
        user = await self.get("/api/v1/users/self")
        contexts = [f"user_{user['id']}", *(f"course_{cid}" for cid in course_ids)]
        events = []
        # Canvas accepts at most ten contexts per calendar query.
        for index in range(0, len(contexts), 10):
            rows = await self.get_all("/api/v1/calendar_events", {
                "type": "event", "start_date": start.isoformat(), "end_date": end.isoformat(),
                "context_codes[]": contexts[index:index + 10],
            })
            for row in rows:
                if row.get("start_at") and row.get("end_at"):
                    events.append({
                        "title": row["title"], "start": as_utc(row["start_at"]).isoformat(),
                        "end": as_utc(row["end_at"]).isoformat(),
                        "location": row.get("location_name") or row.get("location_address") or "",
                        "source": "canvas",
                    })
        return events

    async def announcements(self, course_ids: list[int], since: datetime) -> list[dict]:
        if not course_ids:
            return []
        rows = await self.get_all("/api/v1/announcements", {
            "context_codes[]": [f"course_{cid}" for cid in course_ids],
            "start_date": since.date().isoformat(),
        })
        course_names = {f"course_{cid}": self._course(cid) for cid in course_ids}
        return [{
            "id": row["id"], "title": row["title"],
            "course": course_names.get(row.get("context_code"), ""),
            "posted_at": as_utc(row["posted_at"]).isoformat(), "url": self._link(row.get("html_url")),
            "snippet": html_text(row.get("message") or "")[:240],
        } for row in rows if row.get("posted_at") and as_utc(row["posted_at"]) >= as_utc(since)]

    async def recent_grades(self, course_ids: list[int], since: datetime) -> list[dict]:
        grades = []
        for cid in course_ids:
            try:
                rows = await self.get_all(f"/api/v1/courses/{cid}/students/submissions", {
                    "student_ids[]": "self", "include[]": "assignment",
                    "graded_since": since.isoformat(),
                })
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in {401, 403, 404}:
                    raise
                continue
            for row in rows:
                assignment = row.get("assignment") or {}
                if not row.get("graded_at") or as_utc(row["graded_at"]) < as_utc(since):
                    continue
                if not assignment.get("name") or (row.get("score") is None and row.get("grade") is None):
                    continue
                grades.append({
                    "assignment": assignment["name"], "course": self._course(cid),
                    "score": row.get("score"), "points_possible": assignment.get("points_possible"),
                    "grade": row.get("grade"), "graded_at": as_utc(row["graded_at"]).isoformat(),
                    "url": self._link(assignment.get("html_url") or row.get("preview_url")),
                })
        return grades
