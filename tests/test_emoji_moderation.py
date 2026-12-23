import io
import shutil
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import select

from app.v2 import tables as t
from app.v2.actions import ActionExecutor
from app.v2.card_view import incident_text
from app.v2.config import Settings
from app.v2.content import OCR as ImageOCR
from app.v2.domain import now
from app.v2.emoji_policy import inspect_layout
from app.v2.emoji_text import EmojiText
from app.v2.llm import CheckError, RetryLater
from app.v2.maintenance import Maintenance
from app.v2.pipeline import Pipeline
from conftest import message
from test_community_policy import community
from test_pipeline import Classifier, OCR, check_all, counts
from test_working_notices import execute_pending


def publication(mid, *, offer=False, uid=900, gid=1, variant=0, prefix=""):
    text = (
        prefix
        + "🧩" * 36
        + ("\n✅ 4️⃣5️⃣0️⃣0️⃣\n✅ 👇" if offer else "")
        + "\nhttps://t.me/example"
    )
    offset = len(prefix.encode("utf-16-le")) // 2
    entities = [
        dict(
            type="custom_emoji",
            offset=offset + i * 2,
            length=2,
            custom_emoji_id=str(i + variant),
        )
        for i in range(36)
    ]
    entities.append(
        dict(type="url", offset=len(text.encode("utf-16-le")) // 2 - 20, length=20)
    )
    return message(mid, uid=uid, gid=gid, text=text, entities=entities)


def test_protect_readable_warnings_replies_and_sparse_decorations():
    for prefix in ["Это мошенники! ", "Игра в Берне, 15 мая, 15:00, Markt 1 Bern. "]:
        msg = publication(1, offer=True, prefix=prefix)
        assert (
            inspect_layout(
                msg.text,
                {
                    "entities": [x.model_dump() for x in msg.entities],
                    "links": ["https://t.me/example"],
                },
            )
            is None
        )
    msg = publication(1, offer=True)
    data = {
        "entities": [x.model_dump() for x in msg.entities],
        "links": ["https://t.me/example"],
    }
    assert inspect_layout(msg.text, data)["offer_layout"]
    assert not inspect_layout(msg.text, dict(data, reply_context={"text": "source"}))
    assert not inspect_layout(msg.text, dict(data, entities=data["entities"][:19]))
    assert not inspect_layout(
        msg.text.replace("https://t.me/example", ""),
        {"entities": data["entities"][:-1]},
    )
    assert not inspect_layout(msg.text, dict(data, entities=[data["entities"][0]] * 30))


async def test_local_promotion_uses_normal_fences_and_notices(db, bot, auth):
    await community(db)
    client = Classifier()
    pipeline = Pipeline(db, bot, client, OCR())
    await pipeline.ingest(publication(1, offer=True), 1)
    await check_all(db, pipeline)
    await check_all(db, pipeline)
    assert not client.calls
    async with db.connect() as conn:
        row = (await conn.execute(select(t.checks))).mappings().one()
        assert row["policy_rule"] == "masked_advertising" and row["confidence"] is None
        assert (
            row["model_requested"] is None
            and row["evidence"]["emoji_layout"]["offer_layout"]
        )
        assert "Проверка по правилу группы" in incident_text(dict(row, texts=[]))
    await execute_pending(db, ActionExecutor(db, bot, auth))
    assert [c[0] for c in bot.calls].count("delete_message") == 1
    assert sum(c[0] == "send_message" and "рекламы" in c[2] for c in bot.calls) == 1
    assert await counts(db, t.strikes) == 1


@pytest.mark.parametrize(
    "variant",
    [
        "same",
        "other_emoji",
        "redacted",
        "other_author",
        "expired",
        "corrected",
        "edited",
        "other_group",
    ],
)
async def test_repeat_uses_exact_current_source(db, bot, variant):
    await community(db)
    client = Classifier()
    pipeline = Pipeline(db, bot, client, OCR())
    await pipeline.ingest(publication(1, gid=2 if variant == "other_group" else 1), 1)
    await check_all(db, pipeline)
    async with db.begin() as conn:
        await conn.execute(
            t.items.update().values(
                telegram_date=now()
                - timedelta(minutes=121 if variant == "expired" else 80)
            )
        )
        if variant == "corrected":
            await conn.execute(t.incidents.update().values(human_label="NOT_SCAM"))
        if variant == "redacted":
            await conn.execute(
                t.revisions.update().values(
                    text="", normalized="", content={"redacted": True}
                )
            )
    if variant == "edited":
        await pipeline.ingest(message(1, text="corrected"), 2)
    await pipeline.ingest(
        publication(
            2,
            uid=901 if variant == "other_author" else 900,
            variant=int(variant == "other_emoji"),
        ),
        3,
    )
    await check_all(db, pipeline)
    async with db.connect() as conn:
        current = (
            (
                await conn.execute(
                    select(t.incidents).where(t.incidents.c.incident_key == "message:2")
                )
            )
            .mappings()
            .one()
        )
        assert current["model_label"] == ("SCAM" if variant == "same" else "REVIEW")
    assert await counts(db, t.strikes) == int(variant == "same")


@pytest.mark.parametrize("kind", ["mute", "ban"])
async def test_existing_ban_is_never_replaced_or_claimed(db, bot, auth, kind):
    pipeline = Pipeline(db, bot, Classifier("SCAM"), OCR())
    for mid in range(1, 5 if kind == "mute" else 6):
        await pipeline.ingest(message(mid), mid)
    await check_all(db, pipeline)
    bot.members[(-1001, 900)] = "kicked"
    await execute_pending(db, ActionExecutor(db, bot, auth))
    assert not any(c[0] in {"restrict", "ban_chat_member"} for c in bot.calls)
    async with db.connect() as conn:
        assert (
            await conn.execute(
                select(t.actions.c.state, t.actions.c.error).where(
                    t.actions.c.kind == kind
                )
            )
        ).one() == ("cancelled", "already_banned")


async def test_transient_probe_and_dispatch_preserve_deletion(db, bot, auth):
    pipeline = Pipeline(db, bot, Classifier("SCAM"), OCR())
    await pipeline.ingest(message(), 1)
    original = bot.get_chat_member
    bot.get_chat_member = AsyncMock(side_effect=TimeoutError())
    maintenance = Maintenance(
        db, bot, Settings(_env_file=None, db_url="postgresql://unused")
    )
    await maintenance.tick()
    with pytest.raises(RetryLater, match="membership_unavailable"):
        await check_all(db, pipeline)
    bot.get_chat_member = original
    await check_all(db, pipeline)
    executor = ActionExecutor(db, bot, auth)
    async with db.connect() as conn:
        aid = await conn.scalar(
            select(t.actions.c.id).where(t.actions.c.kind == "delete")
        )
    assert aid
    job = {"payload": {"id": str(aid)}}
    bot.get_chat_member = AsyncMock(side_effect=TimeoutError())
    await maintenance.tick()
    with pytest.raises(RetryLater, match="telegram_preflight_unavailable"):
        await executor.execute(job)
    bot.get_chat_member = original
    await maintenance.tick()
    await executor.execute(job)
    await executor.execute(job)
    assert [x[0] for x in bot.calls].count("delete_message") == 1


async def test_animated_and_video_previews_compose_lines_and_cache():
    files = []
    image = Image.new("RGBA", (48, 48))
    ImageDraw.Draw(image).rectangle((4, 5, 40, 42), fill="white")
    buf = io.BytesIO()
    image.save(buf, "PNG")

    async def download(file_id, destination):
        files.append(file_id)
        destination.write(buf.getvalue())

    stickers = [
        SimpleNamespace(
            emoji="🧩",
            custom_emoji_id=str(i),
            is_animated=i == 0,
            is_video=i == 1,
            thumbnail=SimpleNamespace(file_id=f"thumb{i}", file_size=100),
            file_id=f"file{i}",
            file_size=100,
        )
        for i in range(3)
    ]
    bot = SimpleNamespace(
        download=download, get_custom_emoji_stickers=AsyncMock(return_value=stickers)
    )
    ocr = ImageOCR(bot)

    async def recognize(data, *, block):
        assert block
        with Image.open(io.BytesIO(data)) as sheet:
            assert sheet.height > 120 and sheet.width > 100
            assert sheet.getextrema() == (0, 255)
        return "ПРОДАЖА\nУСЛУГ"

    ocr.recognize = AsyncMock(side_effect=recognize)
    resolver = EmojiText(bot, ocr)
    entities = [
        dict(
            type="custom_emoji",
            custom_emoji_id=str(i % 3),
            offset=i * 2 + int(i >= 3),
            length=2,
        )
        for i in range(6)
    ]
    for _ in range(2):
        result, partial = await resolver.resolve("🧩🧩🧩\n🧩🧩🧩", entities)
        assert partial and "ПРОДАЖА\nУСЛУГ" in result
    assert sorted(files) == ["file2", "thumb0", "thumb1"]
    assert ocr.recognize.await_count == bot.get_custom_emoji_stickers.await_count == 1
    with pytest.raises(CheckError, match="image_size_limit"):
        await ocr.download_image("large", 300000, emoji=True)


async def test_real_tesseract_reads_assembled_animated_previews():
    font_path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    if not font_path.exists() or not shutil.which("tesseract"):
        pytest.skip("Linux OCR integration requires Tesseract and DejaVu")
    font = ImageFont.truetype(str(font_path), 64)

    async def download(file_id, destination):
        im = Image.new("RGBA", (90, 90))
        ImageDraw.Draw(im).text((5, 5), file_id, font=font, fill="white")
        im.save(destination, "WEBP", lossless=True)

    word = "MARKET"
    bot = SimpleNamespace(
        download=download,
        get_custom_emoji_stickers=AsyncMock(
            return_value=[
                SimpleNamespace(
                    emoji="🧩",
                    custom_emoji_id=letter,
                    is_animated=True,
                    is_video=False,
                    thumbnail=SimpleNamespace(file_id=letter, file_size=2000),
                )
                for letter in word
            ]
        ),
    )
    entities = [
        dict(type="custom_emoji", custom_emoji_id=letter, offset=i * 2, length=2)
        for i, letter in enumerate(word)
    ]
    result, partial = await EmojiText(bot, ImageOCR(bot)).resolve(
        "🧩" * len(word), entities
    )
    # Cyrillic and Latin models may select visually identical characters.
    assert partial and word in result.upper().translate(
        str.maketrans("МАРКЕТ", "MAPKET")
    ).replace(" ", "")


@pytest.mark.parametrize("guard", ["admin", "trusted", "observe", "standard"])
async def test_masked_offer_keeps_exemptions_and_mode(db, bot, guard):
    from test_trust_skip import grant

    if guard != "standard":
        await community(db)
    if guard == "admin":
        bot.members[(-1001, 900)] = "administrator"
    if guard == "trusted":
        await grant(db)
    if guard == "observe":
        async with db.begin() as conn:
            await conn.execute(t.group_settings.update().values(mode="observe"))
    client = Classifier()
    pipeline = Pipeline(db, bot, client, OCR())
    await pipeline.ingest(publication(1, offer=True), 1)
    await check_all(db, pipeline)
    assert await counts(db, t.actions) == await counts(db, t.strikes) == 0
    assert bool(client.calls) == (guard == "standard")
