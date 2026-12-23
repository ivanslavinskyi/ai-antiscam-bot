from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
import gzip

import pytest
from sqlalchemy import create_engine, select, text

from app.v2 import storage, tables as t
from app.v2.design_controls import DesignControls
from app.v2.domain import Denied, now
from app.v2.migration import Manifest, import_data
from app.v2.pipeline import Pipeline
from conftest import message
from ops.archive_legacy import archive
from test_pipeline import Classifier, OCR, check_all


async def test_admin_album_keeps_identity_only(db, bot):
    classifier = Classifier()
    p = Pipeline(db, bot, classifier, OCR())
    for mid in (1, 2):
        await p.ingest(message(mid, uid=111, media_group_id="album"), mid)
    await check_all(db, p)
    assert not classifier.calls
    async with db.connect() as c:
        assert (await c.scalars(select(t.revisions.c.content))).all() == [
            storage.REDACTED
        ] * 2
        assert await c.scalar(select(t.checks.c.reason)) == "administrator"


async def test_content_retention_keeps_open_cases_and_review_history(
    db, bot, monkeypatch
):
    monkeypatch.setattr(storage, "BATCH", 2)
    at = now() + timedelta(days=365)
    p = Pipeline(db, bot, Classifier(), OCR())
    cases = [
        ("checked", "OK", None, 31, True),
        ("checked", "OK", None, 29, False),
        ("checked", "SCAM", None, 179, False),
        ("checked", "SCAM", None, 181, True),
        ("review", "OK", None, 190, False),
        ("error", None, None, 190, False),
        ("reviewed", None, "NOT_SCAM", 35, True),
        ("reviewed", "OK", "SCAM", 35, False),
        ("pending", None, None, 300, False),
    ]
    for mid, _ in enumerate(cases, 1):
        await p.ingest(message(mid, uid=800 + mid), mid)
    async with db.begin() as c:
        for mid, (status, model, human, days, _) in enumerate(cases, 1):
            await c.execute(
                t.incidents.update()
                .where(t.incidents.c.incident_key == f"message:{mid}")
                .values(
                    status=status,
                    model_label=model,
                    human_label=human,
                    updated_at=at - timedelta(days=days),
                )
            )
        assert (await storage.preview(c, at))["content"] == 3
    result = await storage.daily(db, at, force=True)
    assert result["counts"]["content"] == 3
    async with db.connect() as c:
        rows = (
            await c.execute(
                select(t.items.c.telegram_message_id, t.revisions.c.content).join(
                    t.revisions, t.revisions.c.item_id == t.items.c.id
                )
            )
        ).all()
        assert len(rows) == len(cases)
        for mid, content in rows:
            assert (content == storage.REDACTED) == cases[mid - 1][-1]
        assert (await storage.preview(c, at))["content"] == 0


async def test_old_revision_without_violation_is_scrubbed_after_week(db, bot):
    p = Pipeline(db, bot, Classifier(), OCR())
    await p.ingest(message(), 1)
    await check_all(db, p)
    await p.ingest(message(text="changed"), 2)
    await check_all(db, p)
    await storage.daily(db, now() + timedelta(days=8), force=True)
    async with db.connect() as c:
        assert (
            await c.scalars(select(t.revisions.c.text).order_by(t.revisions.c.revision))
        ).all() == ["", "changed"]


async def test_daily_batches_preserve_receipts_unresolved_work_and_spending(
    db, bot, monkeypatch
):
    monkeypatch.setattr(storage, "BATCH", 1)
    at = now().astimezone(storage.ZONE).replace(hour=4, minute=30)
    old = at - timedelta(days=101)
    p = Pipeline(db, bot, Classifier(), OCR())
    for i in range(1, 3):
        await p.ingest(message(i), i)
    await check_all(db, p)
    async with db.begin() as c:
        await c.execute(
            t.checks.update().values(
                created_at=old,
                usage={"prompt_tokens": 7, "completion_tokens": 4},
                cost_usd=0.02,
            )
        )
        for i, state in enumerate(("done", "pending")):
            await c.execute(
                t.inbox.insert().values(
                    bot_id=bot.id,
                    update_id=i,
                    state=state,
                    payload={"raw": 1},
                    created_at=at - timedelta(hours=25),
                )
            )
        for state in ("done", "pending", "dead", "running"):
            await c.execute(
                t.jobs.insert().values(
                    kind="test", key=state, state=state, created_at=old, due_at=old
                )
            )
        for state in ("sent", "pending", "unknown"):
            await c.execute(
                t.outbox.insert().values(
                    kind="test", destination=123, key=state, state=state, created_at=old
                )
            )
        for state in ("settled", "unknown", "reserved"):
            await c.execute(
                t.budget.insert().values(
                    chat_id=1,
                    key=state,
                    state=state,
                    reserved=1,
                    spent=0.3,
                    day=old.date().isoformat(),
                    created_at=old,
                )
            )
        for kind in ("action.succeeded", "operator.label", "restriction.observed"):
            await c.execute(t.audit.insert().values(kind=kind, created_at=old))
    assert await storage.daily(db, at - timedelta(minutes=1)) is None
    result = await storage.daily(db, at)
    assert result["counts"] == dict(
        inbox=1, jobs=1, outbox=1, budget=1, audit=1, costs=2, content=0
    )
    assert await storage.daily(db, at + timedelta(minutes=1)) is None
    assert not any((await storage.daily(db, at, force=True))["counts"].values())
    async with db.connect() as c:
        assert (
            await c.scalars(select(t.inbox.c.payload).order_by(t.inbox.c.update_id))
        ).all() == [{}, {"raw": 1}]
        assert set(await c.scalars(select(t.jobs.c.state))) == {
            "dead",
            "pending",
            "running",
        }
        assert set(await c.scalars(select(t.outbox.c.state))) == {"pending", "unknown"}
        assert set(await c.scalars(select(t.audit.c.kind))) == {
            "operator.label",
            "restriction.observed",
        }
        assert set(await c.scalars(select(t.budget.c.state))) == {"unknown", "reserved"}
        totals = await c.scalar(
            select(t.system.c.value).where(t.system.c.key.like("storage:costs:%"))
        )
        assert totals == dict(rows=2, known=2, input=14, output=8, usd=0.04)
        assert (
            await c.scalar(
                select(t.system.c.value).where(t.system.c.key.like("storage:budget:%"))
            )
        )["usd"] == 0.3
        assert "Размер базы" in await storage.report(c)


async def test_storage_private_owner_only(db, auth):
    ui = SimpleNamespace(engine=db, auth=auth, send=AsyncMock())
    for actor, admin in [(222, 222), (111, -2001)]:
        with pytest.raises(Denied):
            await DesignControls.design_private_callback(
                ui, actor, admin, ["v", "storage"]
            )
    ui.send.assert_not_awaited()
    await DesignControls.design_private_callback(ui, 111, 111, ["v", "storage"])
    assert "Хранилище" in ui.send.await_args.args[1]


def test_archive_requires_verified_links_and_roundtrip(test_url, clean_db):
    eng = create_engine(test_url, hide_parameters=True)
    try:
        with eng.begin() as c:
            c.execute(text("SET LOCAL timezone='UTC'"))
            for table in (t.bindings, t.roles, t.aliases, t.group_settings):
                c.execute(table.delete())
            c.execute(t.users.insert().values(id=1, telegram_user_id=77))
            c.execute(
                t.legacy_messages.insert().values(
                    chat_id=1,
                    user_id=1,
                    telegram_message_id=55,
                    text="sample",
                    model_label="OK",
                    model_raw_json={"value": 1},
                )
            )
            manifest = Manifest(
                bot_id=999001,
                primary_chat_id=1,
                primary_telegram_id=-1001,
                primary_admin_id=-2001,
                source_group_ids=[1, 2],
                archived_group_ids=[2],
                owner_ids=[111],
                primary_policy={},
                archive_sha256="0" * 64,
            )
            import_data(c, manifest)
            buf = BytesIO()
            archive(c, "export", buf)
            with pytest.raises(ValueError, match="Archive mismatch"):
                archive(c, "apply", BytesIO(gzip.compress(b"[]")))
            assert c.scalar(select(t.legacy_messages.c.text)) == "sample"
            with c.begin_nested() as tx:
                c.execute(t.legacy_links.delete())
                with pytest.raises(ValueError, match="Incomplete"):
                    archive(c, "apply", BytesIO(buf.getvalue()))
                tx.rollback()
            assert archive(c, "apply", BytesIO(buf.getvalue()))["rows"] == 1
            assert c.scalar(select(t.legacy_messages.c.text)) == ""
            assert c.scalar(select(t.revisions.c.text)) == "sample"
            assert import_data(c, manifest)["already_applied"]
    finally:
        eng.dispose()
