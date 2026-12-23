"""Bounded custom-emoji decoding. Unknown artwork is never guessed as a letter."""

import asyncio
import io
import time
from collections import OrderedDict

from PIL import Image, ImageOps

from app.v2.content import normalize


def glyph(data):
    """One static WebP or the JPEG/WebP thumbnail of an animated sticker."""
    with Image.open(io.BytesIO(data)) as image:
        rgba = image.convert("RGBA")
        alpha = rgba.getchannel("A")
        if alpha.getextrema()[0] < 32:
            # Transparent glyphs can be white, colored or dark on Telegram.
            tile = ImageOps.invert(alpha)
        else:
            tile = rgba.convert("L")
            if tile.getpixel((0, 0)) < 128:
                tile = ImageOps.invert(tile)
        box = ImageOps.invert(tile).getbbox()
        if not box:
            return None
        return ImageOps.contain(tile.crop(box), (40, 44))


def compose_lines(raw, custom, tiles):
    """Preserve word gaps and line breaks. Missing glyphs split words."""
    lines = [[]]
    end = 0
    for entity in custom[:256]:
        start = entity["offset"] * 2
        gap = raw[end:start].decode("utf-16-le", errors="replace")
        end = start + entity["length"] * 2
        if lines[-1] and ("\n" in gap or len(lines[-1]) >= 40):
            if len(lines) >= 24:
                break
            lines.append([])
        elif gap and lines[-1]:
            lines[-1].append(None)
        lines[-1].append(tiles.get(entity.get("custom_emoji_id")))
    lines = [line for line in lines if sum(t is not None for t in line) >= 2]
    if not lines:
        return None
    width = max(sum(t.width + 3 if t else 22 for t in line) for line in lines)
    sheet = Image.new("L", (width + 24, len(lines) * 64 + 16), 255)
    for i, line in enumerate(lines):
        x = 12
        for tile in line:
            if tile:
                sheet.paste(tile, (x, i * 64 + 40 - tile.height // 2))
            x += tile.width + 3 if tile else 22
    output = io.BytesIO()
    sheet.save(output, format="PNG")
    return output.getvalue()


class EmojiText:
    def __init__(self, bot, ocr):
        self.bot, self.ocr = bot, ocr
        self.cache = OrderedDict()
        self.readings = OrderedDict()
        self.lock = asyncio.Lock()

    async def resolve(self, text, entities):
        custom = sorted(
            (e for e in entities if e.get("type") == "custom_emoji"),
            key=lambda e: e["offset"],
        )
        if not custom:
            return text, False
        raw = text.encode("utf-16-le")
        ids = list(dict.fromkeys(e.get("custom_emoji_id") for e in custom))
        # Small decorations do not hide the meaning of otherwise readable text.
        dense = len(custom) >= 3 and sum(e["length"] for e in custom) >= max(
            6, len(raw) // 8
        )
        reading = ""
        try:
            async with asyncio.timeout(12), self.lock:
                await self.fill(ids[:64], dense=dense)
                if dense:
                    reading = await self.read_lines(raw, custom)
        except Exception:
            # Keep all original evidence if Telegram or OCR is unavailable.
            pass
        unread = False
        for e in reversed(custom):
            value = self.cache.get(e.get("custom_emoji_id"))
            replacement = value[1] if value and value[0] > time.monotonic() else None
            start, end = e["offset"] * 2, (e["offset"] + e["length"]) * 2
            if not replacement or not 0 <= start < end <= len(raw):
                unread = True
                continue
            raw = raw[:start] + replacement.encode("utf-16-le") + raw[end:]
        result = raw.decode("utf-16-le", errors="replace")
        if reading:
            result += "\n[Приблизительный OCR эмодзи]\n" + reading
        return result, bool(unread and dense)

    async def read_lines(self, raw, custom):
        tiles = {
            key: value[2]
            for key in {e.get("custom_emoji_id") for e in custom}
            if (value := self.cache.get(key))
            and value[2]
            and value[0] > time.monotonic()
        }
        if not tiles:
            return ""
        key = (
            raw,
            tuple((e["offset"], e["length"], e.get("custom_emoji_id")) for e in custom),
            frozenset(tiles),
        )
        cached = self.readings.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        sheet = await asyncio.to_thread(compose_lines, raw, custom, tiles)
        result = ""
        if sheet:
            result = normalize(await self.ocr.recognize(sheet, block=True)).strip()[
                :800
            ]
            if sum(c.isalnum() for c in result) < 3:
                result = ""
        self.readings[key] = (time.monotonic() + (3600 if result else 60), result)
        if len(self.readings) > 128:
            self.readings.popitem(last=False)
        return result

    async def fill(self, ids, *, dense):
        missing = [
            i
            for i in ids
            if i and (i not in self.cache or self.cache[i][0] <= time.monotonic())
        ]
        if not missing:
            return
        stickers = await self.bot.get_custom_emoji_stickers(custom_emoji_ids=missing)

        async def load(sticker, index):
            value = normalize(sticker.emoji or "").strip()
            tile = None
            if len(value) != 1 or not value.isalnum():
                value = None
                image = (
                    getattr(sticker, "thumbnail", None)
                    if sticker.is_animated or sticker.is_video
                    else sticker
                )
                if image:
                    try:
                        data = await self.ocr.download_image(
                            image.file_id, image.file_size, emoji=True
                        )
                        tile = await asyncio.to_thread(glyph, data)
                        if not dense and index < 8 and tile:
                            single = normalize(await self.ocr.recognize(data)).strip()
                            if len(single) == 1 and single.isalnum():
                                value = single
                    except Exception:
                        pass
            self.cache[sticker.custom_emoji_id] = (
                time.monotonic() + (86400 if value or tile else 60),
                value,
                tile,
            )
            self.cache.move_to_end(sticker.custom_emoji_id)
            while len(self.cache) > 1024:
                self.cache.popitem(last=False)

        await asyncio.gather(
            *(
                load(s, i)
                for i, s in enumerate(stickers)
                if s.custom_emoji_id in missing
            )
        )
