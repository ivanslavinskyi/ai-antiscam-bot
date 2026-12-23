import asyncio
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

from aiogram.exceptions import (
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from sqlalchemy import select

from app.v2 import storage, tables as t
from app.v2.content import extract, normalize
from app.v2.emoji_text import EmojiText
from app.v2.emoji_policy import MaskedAd, inspect_layout, prior_copy
from app.v2.domain import Policy, now
from app.v2.llm import CheckError, RetryLater, PROMPT_VERSION
from app.v2.message_context import MAX_CONTEXT_TEXT
from app.v2.queue import enqueue, emit
from app.v2.review_signals import (
    REASONS,
    author_summary,
    offer_review_signal,
    review_signals,
)
from app.v2.controls import flags
from app.v2.state import (
    ensure_user,
    ensure_member,
    lock_member,
    active_list,
    expire_trust,
    current_binding,
    apply_credit,
    contribute_strike,
    plan_action,
)


async def card(conn, incident, suffix=""):
    binding = await current_binding(conn, incident["chat_id"])
    if binding:
        await emit(
            conn,
            destination=binding["admin_chat_id"],
            kind="incident",
            payload={"id": str(incident["id"])},
            key=f"card:{incident['id']}:{incident['version']}:{suffix}",
            chat_id=incident["chat_id"],
            binding_version=binding["version"],
        )


class Pipeline:
    def __init__(self, engine, bot, classifier, ocr):
        self.engine, self.bot, self.classifier, self.ocr = engine, bot, classifier, ocr
        self.emoji_text = EmojiText(bot, ocr)

    async def ingest(self, message, update_id):
        if message.from_user and message.from_user.id == self.bot.id:
            return
        content = extract(message)
        if not (content["own"] or content["image_file_id"] or content["unsupported"]):
            return
        # aiogram preserves wire edit_date integers in its datetime/int union.
        edited_at = message.edit_date
        if isinstance(edited_at, int):
            edited_at = datetime.fromtimestamp(edited_at, timezone.utc)
        async with self.engine.begin() as conn:
            settings = (
                (
                    await conn.execute(
                        select(t.group_settings)
                        .join(
                            t.aliases, t.aliases.c.chat_id == t.group_settings.c.chat_id
                        )
                        .where(t.aliases.c.telegram_chat_id == message.chat.id)
                        .with_for_update(of=t.group_settings)
                    )
                )
                .mappings()
                .first()
            )
            if (
                not settings
                or settings["lifecycle"] != "connected"
                or settings["mode"] == "paused"
            ):
                return
            gid = settings["chat_id"]
            uid = None
            if message.from_user and not message.sender_chat:
                uid = await ensure_user(
                    conn,
                    message.from_user.id,
                    username=message.from_user.username,
                    first_name=message.from_user.first_name,
                    last_name=message.from_user.last_name,
                )
                await ensure_member(conn, gid, uid)
            author = (
                "sender_chat" if message.sender_chat else "user" if uid else "unknown"
            )
            key = (
                "album:" + message.media_group_id
                if message.media_group_id
                else "message:" + str(message.message_id)
            )
            # Album identity includes the publishing principal.
            if message.media_group_id:
                key += ":" + str(message.sender_chat.id if message.sender_chat else uid)
            existing = (
                (
                    await conn.execute(
                        select(t.items)
                        .where(
                            t.items.c.chat_id == gid,
                            t.items.c.telegram_message_id == message.message_id,
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            digest = hashlib.sha256(
                json.dumps(content, sort_keys=True).encode()
            ).hexdigest()
            if existing:
                last = (
                    (
                        await conn.execute(
                            select(t.revisions).where(
                                t.revisions.c.item_id == existing["id"],
                                t.revisions.c.revision == existing["revision"],
                            )
                        )
                    )
                    .mappings()
                    .one()
                )
                if last["content_hash"] == digest or (
                    last["update_id"] is not None and update_id <= last["update_id"]
                ):
                    return
                iid, revision, key, uid = (
                    existing["id"],
                    existing["revision"] + 1,
                    existing["incident_key"],
                    existing["user_id"],
                )
                await conn.execute(
                    t.items.update()
                    .where(t.items.c.id == iid)
                    .values(revision=revision, edited_at=edited_at or now())
                )
            else:
                iid, revision = uuid.uuid4(), 1
                await conn.execute(
                    t.items.insert().values(
                        id=iid,
                        chat_id=gid,
                        telegram_message_id=message.message_id,
                        user_id=uid,
                        sender_chat_id=message.sender_chat.id
                        if message.sender_chat
                        else None,
                        author_kind=author,
                        revision=revision,
                        media_group_id=message.media_group_id,
                        incident_key=key,
                        telegram_date=message.date,
                        edited_at=edited_at,
                    )
                )
            rid = uuid.uuid4()
            await conn.execute(
                t.revisions.insert().values(
                    id=rid,
                    chat_id=gid,
                    item_id=iid,
                    revision=revision,
                    update_id=update_id,
                    text=content["own"],
                    normalized=normalize(content["own"]),
                    content=content,
                    content_hash=digest,
                )
            )
            incident = (
                (
                    await conn.execute(
                        select(t.incidents)
                        .where(
                            t.incidents.c.chat_id == gid,
                            t.incidents.c.incident_key == key,
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            if incident:
                version = incident["version"] + 1
                await conn.execute(
                    t.incidents.update()
                    .where(t.incidents.c.id == incident["id"])
                    .values(
                        version=version,
                        status="pending",
                        model_label=None,
                        policy_rule=None,
                        confidence=None,
                        human_label=None,
                        updated_at=now(),
                    )
                )
                inc = dict(incident, version=version)
                # Already executed actions stay in history; queued stale actions are invalidated.
                await conn.execute(
                    t.actions.update()
                    .where(
                        t.actions.c.incident_id == incident["id"],
                        t.actions.c.state == "planned",
                    )
                    .values(state="cancelled", error="revision_changed")
                )
                await conn.execute(
                    t.credits.update()
                    .where(t.credits.c.incident_id == incident["id"])
                    .values(eligible=False)
                )
            else:
                inc = dict(
                    id=uuid.uuid4(),
                    chat_id=gid,
                    incident_key=key,
                    user_id=uid,
                    version=1,
                    created_at=now(),
                )
                await conn.execute(t.incidents.insert().values(**inc))
            due = now()
            if message.media_group_id:
                due = min(
                    now() + timedelta(seconds=2),
                    inc["created_at"] + timedelta(seconds=10),
                )
            await enqueue(
                conn,
                "check",
                f"check:{inc['id']}:{inc['version']}",
                {"id": str(inc["id"]), "version": inc["version"]},
                gid,
                due_at=due,
            )

    async def check(self, job):
        iid = uuid.UUID(job["payload"]["id"])
        version = job["payload"]["version"]
        async with self.engine.begin() as conn:
            inc = (
                (await conn.execute(select(t.incidents).where(t.incidents.c.id == iid)))
                .mappings()
                .one()
            )
            if inc["version"] != version or inc["status"] != "pending":
                return
            settings = (
                (
                    await conn.execute(
                        select(t.group_settings).where(
                            t.group_settings.c.chat_id == inc["chat_id"]
                        )
                    )
                )
                .mappings()
                .one()
            )
            if settings["lifecycle"] != "connected" or settings["mode"] == "paused":
                return
            policy = Policy.model_validate(settings["policy"])
            rows = [
                dict(r)
                for r in (
                    await conn.execute(
                        select(
                            t.revisions,
                            t.items.c.telegram_message_id,
                            t.items.c.telegram_date,
                            t.items.c.sender_chat_id,
                            t.items.c.media_group_id,
                        )
                        .join(
                            t.items,
                            (t.items.c.id == t.revisions.c.item_id)
                            & (t.items.c.revision == t.revisions.c.revision),
                        )
                        .where(
                            t.items.c.chat_id == inc["chat_id"],
                            t.items.c.incident_key == inc["incident_key"],
                        )
                        .order_by(t.items.c.telegram_message_id)
                    )
                ).mappings()
            ]
            skip = None
            telegram_user = None
            denied = False
            if inc["user_id"]:
                await expire_trust(conn, inc["chat_id"], inc["user_id"])
                telegram_user = (
                    await conn.execute(
                        select(t.users.c.telegram_user_id).where(
                            t.users.c.id == inc["user_id"]
                        )
                    )
                ).scalar_one()
                denied = bool(
                    await active_list(conn, t.deny, inc["chat_id"], inc["user_id"])
                )
                if not denied and await active_list(
                    conn, t.trust, inc["chat_id"], inc["user_id"]
                ):
                    skip = "trusted"
            tgchat = (
                await conn.execute(
                    select(t.chats.c.telegram_chat_id).where(
                        t.chats.c.id == inc["chat_id"]
                    )
                )
            ).scalar_one()
        # A current local trust grant already exempts this publication. Do not
        # let an unnecessary Telegram membership request turn it into an error.
        # Explicit local deny still takes precedence when resolving lists above.
        if skip == "trusted":
            return await self.finish(inc, version, settings, rows, skip=skip)
        if (
            policy.exempt_admins
            and rows
            and all(r["sender_chat_id"] == tgchat for r in rows)
        ):
            return await self.finish(inc, version, settings, rows, skip="administrator")
        if policy.exempt_admins and telegram_user:
            try:
                member = await self.bot.get_chat_member(tgchat, telegram_user)
                if str(member.status) in {"administrator", "creator"}:
                    skip = "administrator"
            except (
                TelegramNetworkError,
                TelegramServerError,
                TelegramRetryAfter,
                OSError,
            ) as exc:
                if job["attempt"] < 4:
                    raise RetryLater(
                        "membership_unavailable",
                        getattr(exc, "retry_after", 5 * job["attempt"]),
                    ) from exc
                return await self.finish(
                    inc, version, settings, rows, error="membership_unavailable"
                )
            except Exception:
                # Cannot establish exemption or sanction eligibility safely.
                return await self.finish(
                    inc, version, settings, rows, error="membership_unavailable"
                )
        if skip:
            return await self.finish(inc, version, settings, rows, skip=skip)
        if denied:
            # Blacklist is explicit local deny, separately recorded from model classification.
            return await self.finish(inc, version, settings, rows, skip="blacklisted")
        if any(r["content"].get("redacted") for r in rows):
            return await self.finish(
                inc, version, settings, rows, error="content_unavailable"
            )
        community = policy.moderation_profile == "ua_ch_refugees"
        layout = None
        if community and len(rows) == 1 and not rows[0]["media_group_id"]:
            layout = inspect_layout(rows[0]["text"], rows[0]["content"])
        if layout:
            async with self.engine.connect() as conn:
                previous = await prior_copy(conn, inc, rows[0])
            if previous or layout["offer_layout"]:
                reason = (
                    f"Повтор скрытого объявления №{previous} за два часа. Совпадают автор, контакт и эмодзи."
                    if previous
                    else "Объявление скрыто эмодзи. Видны список условий, сумма и указатель на контакт."
                )
                return await self.finish(
                    inc,
                    version,
                    settings,
                    rows,
                    verdict=MaskedAd(reason),
                    evidence={"emoji_layout": layout, "previous_message_id": previous},
                )
        own, quoted, links, contexts = [], [], [], []
        partial, recent = [], []
        captions, signals = [], []
        author = None
        weak_photo = False
        retry_invalid = job["payload"].get("retry_invalid_response", False)
        try:
            for row in rows:
                content = row["content"]
                context = content.get("reply_context")
                if context and context.get("incomplete"):
                    context = await self.restore_local_context(inc, tgchat, context)
                    content = {**content, "reply_context": context}
                    async with self.engine.begin() as conn:
                        await conn.execute(
                            t.revisions.update()
                            .where(
                                t.revisions.c.id == row["id"],
                                t.revisions.c.content != storage.REDACTED,
                            )
                            .values(content=content)
                        )
                    if context["incomplete"] and not community:
                        raise CheckError("reply_context_incomplete")
                    if context["incomplete"]:
                        partial.append("reply_context_incomplete")
                if context:
                    context = dict(context)
                    changed = False
                    for text_key, entity_key in (
                        ("text", "entities"),
                        ("quote", "quote_entities"),
                    ):
                        decoded, unread = await self.emoji_text.resolve(
                            context.get("raw_" + text_key, context.get(text_key, "")),
                            context.get(entity_key, []),
                        )
                        if decoded != context.get(text_key, ""):
                            context.setdefault("raw_" + text_key, context[text_key])
                            context[text_key] = decoded
                            changed = True
                        if unread:
                            partial.append("custom_emoji_unread")
                            context["incomplete"] = True
                            changed = True
                    if changed:
                        content = {**content, "reply_context": context}
                        async with self.engine.begin() as conn:
                            await conn.execute(
                                t.revisions.update()
                                .where(
                                    t.revisions.c.id == row["id"],
                                    t.revisions.c.content != storage.REDACTED,
                                )
                                .values(content=content)
                            )
                if content.get("unsupported"):
                    if not community:
                        raise CheckError("unsupported_media")
                    partial.append("unsupported_media")
                ocr = row["ocr_text"]
                if content.get("image_file_id") and not ocr:
                    try:
                        ocr = await self.ocr.extract(
                            content["image_file_id"], content.get("image_size")
                        )
                    except CheckError:
                        if not community:
                            raise
                        partial.append("image_unread")
                        ocr = ""
                    async with self.engine.begin() as conn:
                        await conn.execute(
                            t.revisions.update()
                            .where(
                                t.revisions.c.id == row["id"],
                                t.revisions.c.content != storage.REDACTED,
                            )
                            .values(ocr_text=ocr)
                        )
                decoded, unread = await self.emoji_text.resolve(
                    row["text"], content.get("entities", [])
                )
                if unread:
                    partial.append("custom_emoji_unread")
                if decoded != row["text"] or unread:
                    content = {
                        **content,
                        "decoded_text": decoded,
                        "custom_emoji_unread": unread,
                    }
                    async with self.engine.begin() as conn:
                        await conn.execute(
                            t.revisions.update()
                            .where(
                                t.revisions.c.id == row["id"],
                                t.revisions.c.content != storage.REDACTED,
                            )
                            .values(content=content)
                        )
                own.append(normalize(decoded + "\n" + ocr))
                captions.append(decoded)
                if content.get("image_file_id") and sum(c.isalnum() for c in ocr) < 12:
                    weak_photo = True
                quoted.append(content.get("quoted_context", "") if not context else "")
                if context or content.get("forwarded"):
                    contexts.append(
                        {
                            "publication_index": len(own) - 1,
                            "forwarded": content.get("forwarded", False),
                            "forward_source": content.get("forward_source"),
                            "reply": context,
                        }
                    )
                links.extend(content.get("links", []))
            if not any(s.strip() for s in own) and not links:
                raise CheckError("no_readable_content")
            if community:
                signals = await review_signals(
                    self.engine, inc, rows[0], captions, weak_photo
                )
                if layout:
                    signals.append("dense_emoji_contact")
                recent = await self.recent_author_messages(inc, rows)
                # Keep exactly the bounded context used by the model in moderator cards.
                async with self.engine.begin() as conn:
                    author = await author_summary(conn, inc, rows[0])
                    saved = (
                        await conn.execute(
                            select(t.revisions.c.content).where(
                                t.revisions.c.id == rows[-1]["id"]
                            )
                        )
                    ).scalar_one()
                    await conn.execute(
                        t.revisions.update()
                        .where(
                            t.revisions.c.id == rows[-1]["id"],
                            t.revisions.c.content != storage.REDACTED,
                        )
                        .values(content={**saved, "recent_author_messages": recent})
                    )
            verdict, meta = await self.classifier.classify(
                inc["chat_id"],
                f"llm:{job['id']}:{job['attempt']}",
                {
                    "own_publication": own,
                    **({"author": author} if author is not None else {}),
                    "links": links,
                    "quoted_context": quoted,
                    "publication_context": contexts,
                    "community_context": policy.context,
                    "moderation_profile": policy.moderation_profile,
                    "retry_invalid_response": retry_invalid,
                    "publication_date": rows[-1]["telegram_date"].isoformat(),
                    "timezone": policy.timezone,
                    "incomplete_evidence": sorted(set(partial)),
                    "review_signals": signals,
                    "recent_author_messages": [
                        {k: r[k] for k in ("message_id", "text", "publication_date")}
                        for r in recent
                    ],
                },
                policy.daily_budget_usd,
            )
        except RetryLater:
            raise
        except CheckError as exc:
            if str(exc) == "provider_invalid_response" and not retry_invalid:
                raise RetryLater(str(exc), 2) from exc
            if (
                str(exc) == "provider_transport"
                or str(exc).startswith("provider_http_5")
            ) and job["attempt"] < 3:
                raise RetryLater(str(exc), 5 * job["attempt"]) from exc
            return await self.finish(inc, version, settings, rows, error=str(exc))
        except Exception:
            return await self.finish(
                inc, version, settings, rows, error="media_or_provider_error"
            )
        original_label = verdict.label
        if community and verdict.label == "OK":
            # Keep this independent of the provider and its confidence. Do not
            # send a local suspicion back as evidence of a violation.
            signal = offer_review_signal(
                captions, author, reply=any(c.get("reply") for c in contexts)
            )
            if signal:
                signals = [*signals, signal]
        if (partial or signals) and verdict.label == "OK":
            verdict = verdict.model_copy(
                update={
                    "label": "REVIEW",
                    "policy_rule": "unclear",
                    "continuation_message_id": None,
                    "reason": REASONS[signals[0]]
                    if signals
                    else "Неполные данные: требуется ручная проверка.",
                }
            )
        await self.finish(
            inc,
            version,
            settings,
            rows,
            verdict=verdict,
            meta=meta,
            evidence={
                **({"author": author} if author is not None else {}),
                **(
                    {"original_label": original_label}
                    if original_label != verdict.label
                    else {}
                ),
                "retried_invalid_response": retry_invalid,
                "review_signals": signals,
                "emoji_layout": layout,
                "incomplete": sorted(set(partial)),
                "recent_author_messages": recent,
                "continuation_message_id": verdict.continuation_message_id,
            },
        )

    async def recent_author_messages(self, inc, rows):
        """Only bounded, preceding, unedited messages from this author and group."""
        if not inc["user_id"] or not rows:
            return []
        first = rows[0]
        async with self.engine.connect() as conn:
            candidates = (
                (
                    await conn.execute(
                        select(
                            t.revisions,
                            t.items.c.telegram_message_id,
                            t.items.c.telegram_date,
                            t.incidents.c.id.label("incident_id"),
                        )
                        .join(
                            t.items,
                            (t.items.c.id == t.revisions.c.item_id)
                            & (t.items.c.revision == t.revisions.c.revision),
                        )
                        .join(
                            t.incidents,
                            (t.incidents.c.chat_id == t.items.c.chat_id)
                            & (t.incidents.c.incident_key == t.items.c.incident_key),
                        )
                        .where(
                            t.items.c.chat_id == inc["chat_id"],
                            t.items.c.user_id == inc["user_id"],
                            t.items.c.telegram_message_id
                            < first["telegram_message_id"],
                            t.items.c.telegram_date <= first["telegram_date"],
                            t.items.c.telegram_date
                            >= first["telegram_date"] - timedelta(seconds=60),
                            t.items.c.edited_at.is_(None),
                            t.incidents.c.id != inc["id"],
                            t.incidents.c.human_label.is_(None),
                            t.incidents.c.legacy.is_(False),
                        )
                        .order_by(t.items.c.telegram_message_id.desc())
                        .limit(3)
                    )
                )
                .mappings()
                .all()
            )
        result = []
        for r in reversed(candidates):
            c = r["content"]
            body = (c.get("decoded_text", r["text"]) + "\n" + r["ocr_text"]).strip()
            if (
                not body
                or len(body) > 600
                or c.get("unsupported")
                or c.get("reply_context")
                or c.get("forwarded")
                or c.get("custom_emoji_unread")
                or (c.get("image_file_id") and not r["ocr_text"])
                or any(e.get("type") == "custom_emoji" for e in c.get("entities", []))
                and "decoded_text" not in c
            ):
                continue
            result.append(
                {
                    "message_id": r["telegram_message_id"],
                    "text": body,
                    "publication_date": r["telegram_date"].isoformat(),
                    "incident_id": str(r["incident_id"]),
                    "revision_id": str(r["id"]),
                }
            )
        return result

    async def restore_local_context(self, inc, tgchat, context):
        """Use only an unedited, already known source in this same work group."""
        source = context.get("source", {})
        if (
            context.get("truncated")
            or source.get("chat_id") != tgchat
            or not source.get("message_id")
        ):
            return context
        async with self.engine.connect() as conn:
            saved = (
                (
                    await conn.execute(
                        select(
                            t.revisions.c.text,
                            t.revisions.c.ocr_text,
                            t.revisions.c.content,
                        )
                        .join(
                            t.items,
                            (t.items.c.id == t.revisions.c.item_id)
                            & (t.items.c.revision == t.revisions.c.revision),
                        )
                        .where(
                            t.items.c.chat_id == inc["chat_id"],
                            t.items.c.telegram_message_id == source["message_id"],
                            t.items.c.incident_key != inc["incident_key"],
                            t.items.c.revision == 1,
                            t.items.c.first_received_at <= inc["created_at"],
                        )
                    )
                )
                .mappings()
                .first()
            )
        if not saved:
            return context
        full = (
            saved["content"].get("decoded_text", saved["text"])
            + "\n"
            + saved["ocr_text"]
        ).strip()
        quote = context.get("quote", "")
        links = saved["content"].get("links", [])
        unread = (
            saved["content"].get("unsupported")
            or (saved["content"].get("image_file_id") and not saved["ocr_text"])
            or saved["content"].get("custom_emoji_unread")
            or (
                any(
                    e.get("type") == "custom_emoji"
                    for e in saved["content"].get("entities", [])
                )
                and "decoded_text" not in saved["content"]
            )
        )
        if (
            not full
            or len(full) > MAX_CONTEXT_TEXT
            or unread
            or (quote and quote not in full)
            or len(links) > 10
            or any(len(x) > 1000 for x in links)
        ):
            return context
        return {
            **context,
            "text": full,
            "entities": [],
            "links": links,
            "coverage": "stored_local",
            "incomplete": False,
            "media_unread": False,
        }

    async def finish(
        self,
        inc,
        version,
        settings,
        rows,
        *,
        verdict=None,
        meta=None,
        error=None,
        skip=None,
        evidence=None,
    ):
        # Membership can change during OCR/model latency. Do network I/O before locks.
        if (
            inc["user_id"]
            and (verdict or skip == "blacklisted")
            and Policy.model_validate(settings["policy"]).exempt_admins
        ):
            async with self.engine.connect() as conn:
                tguser = (
                    await conn.execute(
                        select(t.users.c.telegram_user_id).where(
                            t.users.c.id == inc["user_id"]
                        )
                    )
                ).scalar_one()
                tgchat = (
                    await conn.execute(
                        select(t.chats.c.telegram_chat_id).where(
                            t.chats.c.id == inc["chat_id"]
                        )
                    )
                ).scalar_one()
            try:
                # A verdict is already available. Retry the read here without
                # submitting the publication to the provider a second time.
                for attempt in range(3):
                    try:
                        membership = await self.bot.get_chat_member(tgchat, tguser)
                        break
                    except (
                        TelegramNetworkError,
                        TelegramServerError,
                        TelegramRetryAfter,
                        OSError,
                    ) as exc:
                        delay = getattr(exc, "retry_after", 2**attempt)
                        if attempt == 2 or delay > 15:
                            raise
                        await asyncio.sleep(delay)
                if str(membership.status) in {"administrator", "creator"}:
                    skip, verdict, error = "administrator", None, None
            except Exception:
                error, verdict, skip = "membership_unavailable", None, None
        async with self.engine.begin() as conn:
            # Lock ordering is group -> member -> incident throughout the write services.
            current_settings = (
                (
                    await conn.execute(
                        select(t.group_settings)
                        .where(t.group_settings.c.chat_id == inc["chat_id"])
                        .with_for_update()
                    )
                )
                .mappings()
                .one()
            )
            if inc["user_id"]:
                await lock_member(conn, inc["chat_id"], inc["user_id"])
            current = (
                (
                    await conn.execute(
                        select(t.incidents)
                        .where(t.incidents.c.id == inc["id"])
                        .with_for_update()
                    )
                )
                .mappings()
                .one()
            )
            if current["version"] != version or current["status"] != "pending":
                return
            stale = (
                current_settings["version"] != settings["version"]
                or current_settings["mode"] == "paused"
                or current_settings["lifecycle"] != "connected"
            )
            policy = Policy.model_validate(current_settings["policy"])
            if inc["user_id"]:
                await expire_trust(conn, inc["chat_id"], inc["user_id"])
                if await active_list(
                    conn, t.trust, inc["chat_id"], inc["user_id"]
                ) and not await active_list(
                    conn, t.deny, inc["chat_id"], inc["user_id"]
                ):
                    skip, verdict, error = "trusted", None, None
            if skip in {"trusted", "administrator"}:
                ids = [r["id"] for r in rows]
                if version == 1:
                    await storage.redact(conn, ids, first_check=True)
                elif not current["active_strike"] and current["human_label"] != "SCAM":
                    # A recheck can follow an earlier verdict on the same revision.
                    protected = set(
                        await conn.scalars(
                            select(t.checks.c.revision_id).where(
                                t.checks.c.revision_id.in_(ids),
                                t.checks.c.label == "SCAM",
                            )
                        )
                    )
                    await storage.redact(
                        conn, [rid for rid in ids if rid not in protected]
                    )
                evidence = {}
            evidence = evidence or {}
            local_rule = isinstance(verdict, MaskedAd)
            if local_rule and not evidence["emoji_layout"]["offer_layout"]:
                # An edit or a moderator override can invalidate the original.
                if not await prior_copy(conn, inc, rows[0]):
                    verdict = None
                    error = "repeat_source_changed"
            linked_group = None
            if verdict and verdict.continuation_message_id is not None:
                candidate = next(
                    (
                        r
                        for r in evidence.get("recent_author_messages", [])
                        if r["message_id"] == verdict.continuation_message_id
                    ),
                    None,
                )
                linked = None
                if candidate:
                    linked = (
                        (
                            await conn.execute(
                                select(t.incidents)
                                .join(
                                    t.items,
                                    (t.items.c.chat_id == t.incidents.c.chat_id)
                                    & (
                                        t.items.c.incident_key
                                        == t.incidents.c.incident_key
                                    ),
                                )
                                .join(
                                    t.revisions,
                                    (t.revisions.c.item_id == t.items.c.id)
                                    & (t.revisions.c.revision == t.items.c.revision),
                                )
                                .where(
                                    t.incidents.c.id
                                    == uuid.UUID(candidate["incident_id"]),
                                    t.incidents.c.chat_id == inc["chat_id"],
                                    t.incidents.c.user_id == inc["user_id"],
                                    t.incidents.c.human_label.is_(None),
                                    t.items.c.edited_at.is_(None),
                                    t.revisions.c.id
                                    == uuid.UUID(candidate["revision_id"]),
                                )
                            )
                        )
                        .mappings()
                        .first()
                    )
                if not linked or (
                    linked["model_label"] == "SCAM"
                    and linked["policy_rule"] != verdict.policy_rule
                ):
                    verdict = verdict.model_copy(
                        update={
                            "label": "REVIEW",
                            "policy_rule": "unclear",
                            "continuation_message_id": None,
                            "reason": "Контекст продолжения изменился или не подтверждён.",
                        }
                    )
                else:
                    linked_group = linked["strike_group_id"] or linked["id"]
            aged = any(
                (now() - r["telegram_date"]).total_seconds()
                > policy.max_action_age_seconds
                for r in rows
            )
            status = (
                "skipped"
                if skip
                else "error"
                if error
                else "review"
                if stale or aged
                else "checked"
            )
            values = dict(
                status=status, complete=not bool(error or skip), updated_at=now()
            )
            if verdict:
                if verdict.label == "REVIEW":
                    values.update(status="review", complete=False)
                values.update(
                    model_label=verdict.label,
                    category=verdict.category,
                    policy_rule=verdict.policy_rule,
                    confidence=verdict.confidence,
                    reason=verdict.reason,
                )
                if linked_group:
                    values["strike_group_id"] = linked_group
                if verdict.label == "SCAM" and (
                    (
                        not local_rule
                        and verdict.confidence < policy.confidence_threshold
                    )
                    or verdict.category not in policy.categories
                ):
                    values["status"] = "review"
            else:
                values["reason"] = error or skip
            await conn.execute(
                t.incidents.update()
                .where(t.incidents.c.id == inc["id"])
                .values(**values)
            )
            updated = dict(current, **values)
            # One check per incident revision, album rows link through its publication items.
            await conn.execute(
                t.checks.insert().values(
                    chat_id=inc["chat_id"],
                    revision_id=rows[-1]["id"],
                    incident_id=inc["id"],
                    model_requested=None
                    if local_rule
                    else self.classifier.settings.openai_model,
                    prompt_version=PROMPT_VERSION,
                    policy_version=settings["version"],
                    status="error" if error else "skipped" if skip else "ok",
                    source="live",
                    label=verdict.label if verdict else None,
                    category=verdict.category if verdict else None,
                    policy_rule=verdict.policy_rule if verdict else None,
                    evidence=evidence,
                    confidence=verdict.confidence if verdict else None,
                    reason=error or skip or verdict.reason,
                    error=error,
                    **(meta or {}),
                )
            )
            if verdict and not stale:
                await apply_credit(conn, updated, current_settings)
            automatic = (
                not stale
                and not aged
                and not current["legacy"]
                and current_settings["mode"] == "auto"
                and current_settings["health"] == "healthy"
                and values["status"] == "checked"
            )
            system_paused = (await flags(conn)).get("automatic_paused", False)
            automatic = automatic and not system_paused
            deletion_only = (
                not stale
                and not aged
                and not current["legacy"]
                and current_settings["mode"] == "auto"
                and values["status"] == "checked"
                and current_settings["health_reason"] == "admin_unavailable"
                and policy.delete_when_admin_unavailable
                and not system_paused
            )
            if (automatic or deletion_only) and verdict and verdict.label == "SCAM":
                for row in rows:
                    await plan_action(
                        conn,
                        current_settings,
                        "delete",
                        {
                            "message_id": row["telegram_message_id"],
                            "policy_rule": verdict.policy_rule,
                        },
                        f"delete:{row['id']}",
                        incident=updated,
                        user_id=inc["user_id"],
                    )
                if automatic:
                    await contribute_strike(conn, updated, current_settings)
            if (
                skip == "blacklisted"
                and not stale
                and not aged
                and current_settings["mode"] == "auto"
                and current_settings["health"] == "healthy"
                and not system_paused
            ):
                for row in rows:
                    await plan_action(
                        conn,
                        current_settings,
                        "delete",
                        {"message_id": row["telegram_message_id"]},
                        f"denydelete:{row['id']}",
                        incident=updated,
                        user_id=inc["user_id"],
                    )
            if (
                error
                or verdict
                and (verdict.label == "SCAM" or values["status"] == "review")
            ) and policy.review_enabled:
                await card(conn, updated, "result")
