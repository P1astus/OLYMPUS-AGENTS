from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from hub.core.briefs import publish_brief, verify_numbers
from hub.core.db import Brief, session
from hub.core.notify import notifier


@pytest.mark.parametrize(
    "copy,data,unsupported",
    [
        ("Moves of +3.1%, 3.10 and −2.50%.", {"values": [3.1, -2.5]}, []),
        ("Moves of +3.1%, -3.1% and 13.1%.", {"values": [3.1]}, ["-3.1%", "13.1%"]),
        ("2026-11-30 at 8:00, then 08:30.", {"as_of": "2026-11-30T08:00:00+00:00"}, ["08:30"]),
        ("12/2/2026 and 2026-12-03", {"earnings": ["2026-12-02"]}, ["2026-12-03"]),
        ("The S&P 500 reached 6,500.25; +.5% today.", ["S&P 500", 6500.25, 0.5], []),
        ("AMD and 10-Q; actual value 10.", {"form": "10-Q"}, []),
        ("At 15:15 on 2026-11-30.", {}, ["15:15", "2026-11-30"]),
    ],
)
def test_verify_numbers(copy, data, unsupported):
    assert verify_numbers(copy, data) == unsupported


@pytest.mark.parametrize("use_engine", [False, True])
async def test_publish_brief_saves_and_emits_even_when_push_fails(memory_db, monkeypatch, use_engine):
    push = AsyncMock(side_effect=OSError("offline"))
    monkeypatch.setattr(notifier, "push", push)
    with session() as db:
        with pytest.MonkeyPatch.context() as patch:
            events = []
            patch.setattr(notifier, "publish", lambda name, payload: events.append((name, payload)))
            brief = await publish_brief(
                memory_db if use_engine else db,
                agent="hermes", kind="daily", title="Morning brief",
                summary="Stocks up.\nFutures steady.", body="## Markets",
                data={"snapshot": {}}, sources=[{"title": "Market news", "url": "https://example.test"}],
            )
        saved = db.get(Brief, brief.id)
        assert saved is not None and saved.data == {"snapshot": {}}
        assert saved.read_at is None and saved.created_at.replace(tzinfo=UTC) <= datetime.now(UTC)
        assert saved.sources == [{"title": "Market news", "url": "https://example.test"}]
    push.assert_awaited_once_with("Hermes · Morning brief", "Stocks up. Futures steady.")
    assert events == [("brief", {
        "id": brief.id, "agent": "hermes", "title": "Morning brief",
        "summary": "Stocks up. Futures steady.",
    })]
