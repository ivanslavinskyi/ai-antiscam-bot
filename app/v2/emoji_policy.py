"""Narrow local rules for concealed promotions in the Swiss group profile."""

import re
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select

from app.v2 import tables as t
from app.v2.content import normalize
from app.v2.review_signals import CAUTION

CONTACT = re.compile(
    r"(?i)(?:https?://|(?:www\.)?t\.me/)\S+|(?<!\w)@\w{4,}|"
    r"[\w.+-]+@[\w.-]+\.\w+|\+\d(?:[ ()-]*\d){7,14}"
)


@dataclass(frozen=True)
class MaskedAd:
    reason: str
    label: str = "SCAM"
    policy_rule: str = "masked_advertising"
    category: str = "other"
    confidence: None = None
    continuation_message_id: None = None


def inspect_layout(text, content):
    """Measure Telegram UTF-16 spans in the original publication, never OCR."""
    if any(
        content.get(k)
        for k in ("reply_context", "quoted_context", "image_file_id", "unsupported")
    ):
        return None
    entities = content.get("entities", [])
    custom = [e for e in entities if e["type"] == "custom_emoji"]
    if len(custom) < 20:
        return None
    total = len(text.encode("utf-16-le")) // 2
    covered = 0
    end = 0
    for e in sorted(custom, key=lambda x: x["offset"]):
        if not e.get("custom_emoji_id") or e["offset"] < end or e["length"] <= 0:
            return None
        end = e["offset"] + e["length"]
        if end > total:
            return None
        covered += e["length"]
    if covered * 2 < total:
        return None
    if not (
        content.get("links")
        or CONTACT.search(text)
        or any(
            e["type"] in {"mention", "text_mention", "phone_number"} for e in entities
        )
    ):
        return None
    plain = (
        CONTACT.sub(" ", normalize(text)).replace("\ufe0f", "").replace("\u20e3", "")
    )
    # Readable captions (including warnings and event details) need semantic review.
    if CAUTION.search(plain.casefold()) or re.search(r"[^\W\d_]{2,}", plain):
        return None
    checklist = len(re.findall(r"(?m)^[ \t]*(?:✅|☑|✔|🔹|•)", plain))
    price = bool(re.search(r"\d{4,}|\d+\s*(?:₽|₴|€|\$)", plain))
    return {
        "count": len(custom),
        "covered_units": covered,
        "total_units": total,
        "offer_layout": checklist >= 2
        and price
        and any(k in plain for k in ("👇", "👉", "⬇", "📩", "📲")),
    }


async def prior_copy(conn, inc, row):
    """content_hash covers the original text, links, emoji IDs and offsets."""
    if not inc["user_id"]:
        return None
    return await conn.scalar(
        select(t.items.c.telegram_message_id)
        .select_from(t.items)
        .join(
            t.revisions,
            (t.revisions.c.item_id == t.items.c.id)
            & (t.revisions.c.revision == t.items.c.revision),
        )
        .join(
            t.incidents,
            (t.incidents.c.chat_id == t.items.c.chat_id)
            & (t.incidents.c.incident_key == t.items.c.incident_key),
        )
        .where(
            t.items.c.chat_id == inc["chat_id"],
            t.items.c.user_id == inc["user_id"],
            t.items.c.telegram_message_id < row["telegram_message_id"],
            t.items.c.telegram_date >= row["telegram_date"] - timedelta(hours=2),
            t.items.c.telegram_date <= row["telegram_date"],
            t.items.c.media_group_id.is_(None),
            t.items.c.edited_at.is_(None),
            t.revisions.c.content_hash == row["content_hash"],
            t.revisions.c.content["redacted"].as_boolean().is_not(True),
            t.incidents.c.human_label.is_distinct_from("NOT_SCAM"),
        )
        .order_by(t.items.c.telegram_date.desc())
        .limit(1)
    )
