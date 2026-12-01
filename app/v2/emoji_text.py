"""Bounded custom-emoji decoding. Unknown artwork is never guessed as a letter."""

import asyncio
import time
from collections import OrderedDict

from app.v2.content import normalize


class EmojiText:
    def __init__(self, bot, ocr):
        self.bot, self.ocr = bot, ocr
        self.cache = OrderedDict()
        self.lock = asyncio.Lock()

    async def resolve(self, text, entities):
        custom = [e for e in entities if e.get("type") == "custom_emoji"]
        if not custom:
            return text, False
        raw = text.encode("utf-16-le")
        ids = list(dict.fromkeys(e.get("custom_emoji_id") for e in custom))
        # Small decorations do not hide the meaning of otherwise readable text.
        dense = len(custom) >= 3 and sum(e["length"] for e in custom) >= max(
            6, len(raw) // 8
        )
        async with self.lock:
            try:
                async with asyncio.timeout(10):
                    await self.fill(ids[:64])
            except Exception:
                # Missing Telegram data/OCR is recorded as incomplete, never fabricated.
                pass
            unread = 0
            for e in sorted(custom, key=lambda x: x["offset"], reverse=True):
                value = self.cache.get(e.get("custom_emoji_id"))
                replacement = (
                    value[1] if value and value[0] > time.monotonic() else None
                )
                if replacement is None:
                    unread += 1
                    continue
                start, end = e["offset"] * 2, (e["offset"] + e["length"]) * 2
                if 0 <= start < end <= len(raw):
                    raw = raw[:start] + replacement.encode("utf-16-le") + raw[end:]
            return raw.decode("utf-16-le"), bool(unread and dense)

    async def fill(self, ids):
        missing = [
            i
            for i in ids
            if i and (i not in self.cache or self.cache[i][0] <= time.monotonic())
        ]
        if not missing:
            return
        stickers = await self.bot.get_custom_emoji_stickers(custom_emoji_ids=missing)
        ocr_count = 0
        for sticker in stickers:
            value = normalize(sticker.emoji or "").strip()
            # A readable Unicode alt character can be decoded without downloading art.
            if len(value) != 1 or not value.isalnum():
                value = None
                if not sticker.is_animated and not sticker.is_video and ocr_count < 8:
                    ocr_count += 1
                    try:
                        result = normalize(
                            await self.ocr.extract(sticker.file_id, sticker.file_size)
                        ).strip()
                        if len(result) == 1 and result.isalnum():
                            value = result
                    except Exception:
                        pass
            self.cache[sticker.custom_emoji_id] = (
                time.monotonic() + (86400 if value else 60),
                value,
            )
            self.cache.move_to_end(sticker.custom_emoji_id)
            while len(self.cache) > 1024:
                self.cache.popitem(last=False)
