import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, create_engine

import hub.core.db as db
import hub.core.notify as notify
from hub.core.db import PushSubscription, select, session
from hub.core.notify import Notifier, generate_vapid_keys


@pytest.fixture
def memdb(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(db, "_engine", engine)
    return engine


async def _collect(n: int, agen, out: list):
    async for item in agen:
        out.append(item)
        if len(out) >= n:
            return


async def test_publish_fans_out_to_all_subscribers():
    n = Notifier()
    a, b = [], []
    ta = asyncio.create_task(_collect(2, n.subscribe(), a))
    tb = asyncio.create_task(_collect(2, n.subscribe(), b))
    await asyncio.sleep(0.01)
    assert len(n._subscribers) == 2
    n.publish("action", {"id": 1})
    n.publish("alert", {"m": "x"})
    await asyncio.wait_for(asyncio.gather(ta, tb), 1)
    expected = [("action", {"id": 1}), ("alert", {"m": "x"})]
    assert a == expected and b == expected
    await asyncio.sleep(0.01)
    assert not n._subscribers  # unregistered on exit


async def test_unsubscribes_on_cancel():
    n = Notifier()
    t = asyncio.create_task(_collect(5, n.subscribe(), []))
    await asyncio.sleep(0.01)
    assert len(n._subscribers) == 1
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)
    assert not n._subscribers


async def test_overflow_drops_oldest(monkeypatch):
    monkeypatch.setattr(notify, "QUEUE_SIZE", 2)
    n = Notifier()
    gen = n.subscribe()
    first = asyncio.create_task(gen.__anext__())
    await asyncio.sleep(0.01)
    # fill beyond capacity (2) before the waiting subscriber is scheduled
    for i in range(4):
        n.publish("e", {"i": i})
    got = [await first]
    got.append(await gen.__anext__())
    assert [d["i"] for _, d in got] == [2, 3]
    await gen.aclose()


async def test_push_noop_without_vapid(monkeypatch, memdb):
    monkeypatch.setattr(
        notify, "get_settings", lambda: SimpleNamespace(vapid_public_key="", vapid_private_key="")
    )
    with session() as s:
        s.add(PushSubscription(endpoint="https://p/1", keys_json='{"p256dh":"a","auth":"b"}'))
        s.commit()

    def boom(*a, **k):
        raise AssertionError("must not send")

    monkeypatch.setattr(Notifier, "_webpush_blocking", staticmethod(boom))
    await Notifier().push("t", "b")


class _Gone(Exception):
    def __init__(self, code):
        self.response = SimpleNamespace(status_code=code)


async def test_push_sends_and_prunes_dead_subscriptions(monkeypatch, memdb):
    monkeypatch.setattr(
        notify,
        "get_settings",
        lambda: SimpleNamespace(vapid_public_key="pub", vapid_private_key="priv", vapid_subject="mailto:a@b.c"),
    )
    with session() as s:
        for ep in ("ok", "gone", "err"):
            s.add(PushSubscription(endpoint=f"https://p/{ep}", keys_json='{"p256dh":"a","auth":"b"}'))
        s.commit()
    sent = []

    def fake(sub_info, payload, private_key, subject):
        ep = sub_info["endpoint"]
        sent.append((ep, payload))
        if ep.endswith("gone"):
            raise _Gone(410)
        if ep.endswith("err"):
            raise _Gone(500)

    monkeypatch.setattr(Notifier, "_webpush_blocking", staticmethod(fake))
    await Notifier().push("Title", "Body", "/x")
    assert len(sent) == 3
    assert '"title": "Title"' in sent[0][1] and '"url": "/x"' in sent[0][1]
    with session() as s:
        left = {p.endpoint for p in s.exec(select(PushSubscription)).all()}
    assert left == {"https://p/ok", "https://p/err"}


def test_generate_vapid_keys(capsys):
    keys = generate_vapid_keys()
    out = capsys.readouterr().out
    assert "VAPID_PUBLIC_KEY=" in out and "VAPID_PRIVATE_KEY=" in out
    assert keys["VAPID_PUBLIC_KEY"].startswith("B")  # uncompressed EC point
