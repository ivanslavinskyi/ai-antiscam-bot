"""Community-only review hints. A hint can never trigger enforcement."""

import re
from datetime import timedelta

from sqlalchemy import select

from app.v2 import tables as t
from app.v2.content import normalize

REASONS = {
    "dense_emoji_contact": "В публикации много пользовательских эмодзи и указан контакт. Проверьте исходное сообщение.",
    "repeated_found_wallet": "Похожее объявление о найденном кошельке уже поступало от другого автора. Сверьте детали.",
    "found_wallet_photo": "На фото к объявлению о найденном кошельке мало читаемого текста. Проверьте изображение.",
    "money_redirect": "Предложение денег с переходом на другой аккаунт. Проверьте условия.",
    "crypto_contact": "Возможен поиск контрагента для сделки с криптовалютой. Проверьте запрос.",
}

WALLET = r"кошел[еёь]|гаман[ецьк]|портмоне|wallet"
FOUND = re.compile(r"\b(?:нашел|нашл[аио]|найден|знайш|знайден|found\b)")
CAUTION = re.compile(
    r"\b(?:скам|шахра|мошенн|обман|осторож|обереж|предупреж|увага|scam|beware)"
)
PLACE = re.compile(
    r"\b(?:возле|около|рядом с|біля|поряд з|у|в|на|near|by|at|in) "
    r"(?:the )?(?:(?:музе[яйю]|вокзал[аеу]?|станци[ия]|станції|остановк[ие]|зупинці|museum) )?"
    r"""[«"“]?([^\W\d_]{4,})\b"""
)


def canonical(text):
    return " ".join(normalize(text).casefold().replace("ё", "е").split())


def found_wallet(text):
    return bool(
        FOUND.search(text) and re.search(WALLET, text) and not CAUTION.search(text)
    )


def same_story(current, previous):
    previous = canonical(previous)
    if not found_wallet(previous):
        return False
    # A location in common or an exact repost. No fuzzy match on generic
    # ownership questions or on a wallet mention alone.
    return current == previous or bool(
        (set(PLACE.findall(current)) & set(PLACE.findall(previous)))
        - {"личку", "личке", "приват", "директ", "сообщения", "котором", "нем"}
    )


async def repeated_story(engine, inc, first, text):
    if not inc["user_id"]:
        return False
    query = (
        select(t.revisions.c.text)
        .join(
            t.items,
            (t.items.c.id == t.revisions.c.item_id)
            & (t.items.c.revision == t.revisions.c.revision),
        )
        .where(
            t.items.c.chat_id == inc["chat_id"],
            t.items.c.user_id != inc["user_id"],
            t.items.c.telegram_date >= first["telegram_date"] - timedelta(days=30),
            t.items.c.telegram_date <= first["telegram_date"],
            t.items.c.telegram_message_id < first["telegram_message_id"],
            t.revisions.c.text.op("~*")(WALLET),
        )
        .order_by(t.items.c.telegram_date.desc())
        .limit(100)
    )
    async with engine.connect() as conn:
        return any(same_story(text, row) for row in await conn.scalars(query))


async def review_signals(engine, inc, first, captions, weak_photo):
    text = canonical(" ".join(captions))
    signals = []
    if CAUTION.search(text):
        return signals
    if found_wallet(text):
        if weak_photo:
            signals.append("found_wallet_photo")
        if await repeated_story(engine, inc, first, text):
            signals.insert(0, "repeated_found_wallet")
    if (
        re.search(
            r"деньг|денег|грош|финансов|фінансов|(?:дам|скину|переведу).{0,20}\d", text
        )
        and re.search(r"\+|плюс", text)
        and re.search(
            r"(?:втор|друг|запасн|інш)\w*.{0,18}(?:проф[иі]л|акк|акаун)", text
        )
    ):
        signals.append("money_redirect")
    if (
        re.search(r"к кому|до кого|кто прода[еє]т|хто продає|дайте контакт", text)
        and re.search(r"покупк|куп[иі]|прода|обм[еі]н", text)
        and re.search(r"крипт(?:у|и|ы|а|ой|овалют\w*)\b|usdt|юс\s*дт|тезер", text)
        and not re.search(r"бирж|бірж|банк|комисс|коміс|платформ", text)
    ):
        signals.append("crypto_contact")
    return signals
