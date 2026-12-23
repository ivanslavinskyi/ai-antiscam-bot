"""Bounded PostgreSQL retention. Keep moderation and idempotency identities."""

import asyncio
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from app.v2 import tables as t
from app.v2.domain import now

ZONE = ZoneInfo("Europe/Zurich")
KEY = "storage:daily"
BATCH = 250
REDACTED = {"redacted": True}


async def redact(conn, ids, *, first_check=False):
    if not ids:
        return
    await conn.execute(
        t.revisions.update()
        .where(t.revisions.c.id.in_(ids))
        .values(text="", normalized="", ocr_text="", content=REDACTED)
    )
    if first_check:
        return
    # A completed receipt from before the upgrade can still carry a raw copy.
    await conn.execute(
        t.inbox.update()
        .where(
            t.inbox.c.state == "done",
            t.inbox.c.payload != {},
            t.inbox.c.chat_id == t.revisions.c.chat_id,
            t.inbox.c.update_id == t.revisions.c.update_id,
            t.revisions.c.id.in_(ids),
        )
        .values(payload={})
    )
    await conn.execute(
        t.checks.update()
        .where(t.checks.c.revision_id.in_(ids), t.checks.c.evidence != {})
        .values(evidence={})
    )


# Only terminal rows are eligible. Previously confirmed violations survive edits.
CONTENT = """
 FROM message_revisions r
 JOIN message_items m ON m.id=r.item_id AND m.chat_id=r.chat_id
 JOIN incidents i ON i.chat_id=m.chat_id AND i.incident_key=m.incident_key
 LEFT JOIN legacy_message_links l ON l.revision_id=r.id
 LEFT JOIN messages s ON l.legacy_message_id=s.id
 WHERE r.content <> '{"redacted": true}' AND i.status IN ('checked','reviewed','legacy','skipped')
 AND NOT EXISTS (SELECT 1 FROM telegram_actions a WHERE a.incident_id=i.id
                  AND a.state IN ('planned','in_flight','unknown'))
 AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.kind='incident'
                 AND o.state NOT IN ('sent','cancelled') AND o.payload->>'id'=i.id::text)
 AND CASE
    WHEN i.active_strike OR i.human_label='SCAM'
      OR (i.status='skipped' AND r.id IN (SELECT revision_id FROM checks WHERE label='SCAM'))
      OR (i.model_label='SCAM' AND i.human_label IS NULL)
      OR i.reason='blacklisted'
      OR (r.revision<m.revision AND (
          r.id IN (SELECT revision_id FROM checks WHERE label='SCAM')
          OR i.id IN (SELECT incident_id FROM decisions WHERE label='SCAM')))
        THEN greatest(CASE WHEN i.status='legacy' THEN i.created_at ELSE i.updated_at END,r.created_at,
          s.human_labeled_at)<:scam
    WHEN i.status='skipped' AND i.reason IN ('trusted','administrator') THEN true
    WHEN r.revision<m.revision THEN greatest(r.created_at,m.edited_at)<:week
    WHEN i.human_label='NOT_SCAM' OR i.model_label='OK'
        THEN greatest(CASE WHEN i.status='legacy' THEN i.created_at ELSE i.updated_at END,r.created_at,
          s.human_labeled_at)<:month
    ELSE false END
"""
RULES = {
    "inbox": " FROM inbox_updates r WHERE state='done' AND payload <> '{}' AND created_at<:day",
    "jobs": " FROM jobs r WHERE state='done' AND greatest(due_at,created_at)<:week",
    "outbox": """ FROM outbox r WHERE state IN ('sent','cancelled') AND created_at<:month
        AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.key='outbox:'||r.id::text AND j.state<>'done')""",
    "audit": """ FROM audit_events r WHERE created_at<:quarter
        AND kind IN ('health.changed','action.succeeded','action.failed')""",
    "content": CONTENT,
    "costs": """ FROM checks r WHERE created_at<:quarter
        AND (usage <> '{}' OR cost_usd IS NOT NULL)""",
    "budget": """ FROM budget_reservations r WHERE state='settled' AND created_at<:quarter
        AND day < :budget_day""",
}
TABLES = {"jobs": t.jobs, "outbox": t.outbox, "audit": t.audit}


def cutoffs(at):
    return dict(
        day=at - timedelta(days=1),
        week=at - timedelta(days=7),
        month=at - timedelta(days=30),
        quarter=at - timedelta(days=90),
        scam=at - timedelta(days=180),
        budget_day=(at - timedelta(days=90)).date().isoformat(),
    )


async def preview(conn, at):
    return {
        key: await conn.scalar(text("SELECT count(*)" + rule), cutoffs(at))
        for key, rule in RULES.items()
    }


async def aggregate(conn, key, ids):
    # Moving a batch and incrementing its UTC group/day totals are atomic.
    if key == "costs":
        source = """SELECT chat_id, (created_at AT TIME ZONE 'UTC')::date AS day,
            cost_usd AS usd,
            CASE WHEN jsonb_typeof(usage->'prompt_tokens')='number' THEN (usage->>'prompt_tokens')::numeric END AS input,
            CASE WHEN jsonb_typeof(usage->'completion_tokens')='number' THEN (usage->>'completion_tokens')::numeric END AS output
            FROM checks WHERE id=ANY(:ids)"""
    else:
        source = """SELECT chat_id,day,spent AS usd,0 AS input,0 AS output
                    FROM budget_reservations WHERE id=ANY(:ids)"""
    # Budget settlements and provider usage are distinct ledgers. Never add them together.
    fields = {
        "rows": "count(*)",
        "known": "count(usd)",
        "usd": "sum(usd::numeric)",
        "input": "sum(input)",
        "output": "sum(output)",
    }
    values = ", ".join(f"'{k}', coalesce({v},0)" for k, v in fields.items())
    merge = ", ".join(
        f"'{k}',(system_state.value->>'{k}')::numeric+(excluded.value->>'{k}')::numeric"
        for k in fields
    )
    await conn.execute(
        text(f"""
        INSERT INTO system_state(key,value)
        SELECT 'storage:'||'{key}'||':'||chat_id||':'||day, jsonb_build_object({values})
        FROM ({source}) entries GROUP BY chat_id,day ORDER BY chat_id,day
        ON CONFLICT(key) DO UPDATE SET value=jsonb_build_object({merge}), updated_at=now()
    """),
        {"ids": ids},
    )
    if key == "costs":
        await conn.execute(
            t.checks.update()
            .where(t.checks.c.id.in_(ids))
            .values(usage={}, cost_usd=None)
        )
    else:
        await conn.execute(t.budget.delete().where(t.budget.c.id.in_(ids)))


async def batch(conn, key, at, after=None):
    where = RULES[key]
    if after is not None:
        where += " AND r.id>:after"
    locks = "r,i" if key == "content" else "r"
    ids = (
        await conn.scalars(
            text(
                "SELECT r.id"
                + where
                + f" ORDER BY r.id LIMIT {BATCH} FOR UPDATE OF {locks} SKIP LOCKED"
            ),
            dict(cutoffs(at), after=after),
        )
    ).all()
    if ids:
        if key == "content":
            await redact(conn, ids)
        elif key == "inbox":
            await conn.execute(
                t.inbox.update().where(t.inbox.c.id.in_(ids)).values(payload={})
            )
        elif key in TABLES:
            table = TABLES[key]
            await conn.execute(table.delete().where(table.c.id.in_(ids)))
        else:
            await aggregate(conn, key, ids)
    return ids


async def size(conn):
    return await conn.scalar(text("SELECT pg_database_size(current_database())"))


async def save(conn, value):
    await conn.execute(
        insert(t.system)
        .values(key=KEY, value=value)
        .on_conflict_do_update(
            index_elements=["key"], set_={"value": value, "updated_at": now()}
        )
    )


async def daily(engine, at=None, force=False):
    at = at or now()
    local = at.astimezone(ZONE)
    if not force and (local.hour, local.minute) < (4, 30):
        return
    today = local.date().isoformat()
    async with engine.begin() as conn:
        if not await conn.scalar(text("SELECT pg_try_advisory_xact_lock(21400001)")):
            return
        prev = (
            await conn.scalar(select(t.system.c.value).where(t.system.c.key == KEY))
            or {}
        )
        if not prev and not force and local.hour != 4:
            return
        if prev.get("running", 0) > at.timestamp() - 3600:
            return
        if not force and prev.get("date") == today and not prev.get("running"):
            return
        history = [s for s in prev.get("samples", []) if s[0] != today][-30:]
        state = dict(
            date=today,
            running=at.timestamp(),
            samples=history + [[today, await size(conn)]],
            counts={},
        )
        await save(conn, state)
    try:
        for key in RULES:
            after = None
            state["counts"][key] = 0
            while True:
                async with engine.begin() as conn:
                    await conn.execute(text("SET LOCAL lock_timeout='1s'"))
                    await conn.execute(text("SET LOCAL statement_timeout='20s'"))
                    ids = await batch(conn, key, at, after)
                state["counts"][key] += len(ids)
                if len(ids) < BATCH:
                    break
                after = ids[-1]
                await asyncio.sleep(0.05)
    except asyncio.CancelledError:
        state["error"] = "Interrupted"
        raise
    except Exception as exc:
        state["error"] = type(exc).__name__
        raise
    finally:
        state.pop("running")
        state["finished"] = now().astimezone(ZONE).strftime("%d.%m.%Y %H:%M")
        async with engine.begin() as conn:
            await save(conn, state)
    return state


async def report(conn):
    state = (
        await conn.scalar(select(t.system.c.value).where(t.system.c.key == KEY)) or {}
    )
    current = await size(conn)
    lines = ["💾 Хранилище", f"Размер базы: {current / 2**20:.1f} МиБ"]
    samples = state.get("samples", [])
    if samples:
        since, baseline = samples[max(0, len(samples) - 8)]
        lines.append(f"Изменение с {since}: {(current - baseline) / 2**20:+.1f} МиБ")
    lines.append("Очистка ежедневно в 04:30 (Цюрих)")
    if state.get("running"):
        lines.append("Очистка не завершена")
    if state.get("finished"):
        lines.append("Последний запуск: " + state["finished"])
    if state.get("error"):
        lines.append("Ошибка: " + state["error"])
    labels = dict(
        content="Очищено версий",
        inbox="Очищено входящих",
        jobs="Удалено заданий",
        outbox="Удалено отправок",
        audit="Удалено технических событий",
        costs="Сведено расходов модели",
        budget="Сведено списаний",
    )
    lines.extend(
        f"{labels[k]}: {v}" for k, v in state.get("counts", {}).items() if k in labels
    )
    return "\n".join(lines)
