"""Community-only review hints. A hint can never trigger enforcement."""

import re
from datetime import timedelta

from sqlalchemy import func, select

from app.v2 import tables as t
from app.v2.content import normalize

REASONS = {
    "loan_offer": "Возможно предложение оформить кредит или закрыть долг. Проверьте, какую помощь предлагает автор.",
    "vague_financial_aid": "Автор предлагает финансовую помощь без понятных условий. Проверьте цель предложения.",
    "repeat_pitch": "Неясное предложение заработка после недавних нарушений. Проверьте текущую публикацию.",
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


async def author_summary(conn, inc, first):
    """One snapshot, scoped to the author and group. Counts saturate at 5 and 2."""
    if not inc["user_id"]:
        return None
    prior = (
        t.items.c.chat_id == inc["chat_id"],
        t.items.c.user_id == inc["user_id"],
        t.items.c.incident_key != inc["incident_key"],
        t.items.c.telegram_message_id < first["telegram_message_id"],
        t.items.c.telegram_date <= first["telegram_date"],
    )
    posts = select(t.items.c.incident_key).where(*prior).distinct().limit(5)
    # Use receipt time for strike events, so a queued retry cannot import later
    # sanctions. Check the original publication order separately (also on edits).
    cutoff = first["created_at"]
    strikes = (
        select(t.strikes.c.incident_id)
        .join(t.incidents, t.incidents.c.id == t.strikes.c.incident_id)
        .where(
            t.strikes.c.chat_id == inc["chat_id"],
            t.strikes.c.user_id == inc["user_id"],
            t.strikes.c.kind == "incident",
            t.strikes.c.delta > 0,
            t.strikes.c.revoked_at.is_(None),
            t.strikes.c.created_at.between(cutoff - timedelta(minutes=15), cutoff),
            t.incidents.c.active_strike.is_(True),
            select(t.items.c.id)
            .where(*prior, t.items.c.incident_key == t.incidents.c.incident_key)
            .exists(),
        )
        .limit(2)
    )
    count, recent = (
        await conn.execute(
            select(
                select(func.count()).select_from(posts.subquery()).scalar_subquery(),
                select(func.count()).select_from(strikes.subquery()).scalar_subquery(),
            )
        )
    ).one()
    return {"posts": count, **({"strikes_15m": recent} if recent else {})}


_LOAN = re.compile(
    r"\b(?:кредит\w*|займ(?:ы|и|ами|ом|ов|у|а)?|заем\w*|позик\w*|ссуд\w*|"
    r"[иі]потек\w*|долг(?:и|ами|ов|ом)?|борг\w*|loans?|credit|debts?|mortgages?)\b"
)
_PROVIDER = re.compile(
    r"\b(?:помогу|помогаю|допоможу|допомагаю|оформлю|оформляю|выдаю|видаю|"
    r"закрою|закрываю|закрию|закриваю|погашу|спишу|решу|вирішу|дам|предлагаю|пропоную|"
    r"могу помочь|можу допомогти|"
    r"i (?:can |will )?(?:offer|arrange|help|provide|clear))\b"
)
_INFORMATION = re.compile(
    r"\b(?:разобр\w*|розібра\w*|объясн\w*|поясн\w*|переве(?:сти|ду)|перекла\w*|"
    r"поделюсь|поділюсь|опыт\w*|досвід\w*|услови\w*|умов\w*|письм\w*|лист(?:а|ом)?|"
    r"совет\w*|порад\w*|сво[йюиєе]\w*|ищу|шукаю|подскажите|підкажіть|"
    r"translate|explain|understand|experience|terms|my own)\b"
)


def offer_review_signal(captions, author, *, reply):
    """Local veto of an OK only. No trigger based solely on author history."""
    text = canonical(" ".join(captions))
    if reply or not text or CAUTION.search(text) or _INFORMATION.search(text):
        return None
    if _PROVIDER.search(text) and (
        _LOAN.search(text)
        or re.search(r"\b(?:решу|вирішу) проблем[иы] (?:с|з) банк\w*", text)
    ):
        return "loan_offer"
    if not author:
        return None
    repeated = author.get("strikes_15m", 0) >= 2
    if (author["posts"] == 0 or repeated) and re.fullmatch(
        r"(?:помогу|могу помочь|помогаю|допоможу|можу допомогти|допомагаю) "
        r"(?:(?:с |з )?(?:деньгами|грошима)|матер[иі]ально|ф[иі]нансово)[\W_]*",
        text,
    ):
        return "vague_financial_aid"
    if (
        repeated
        and len(text) <= 140
        and (
            re.search(
                r"\b(?:темк\w*|схемк\w*|заработ\w*|зароб[іи]т\w*|подработк\w*|підробітк\w*)\b",
                text,
            )
            and re.search(
                r"\d\s*(?:[кkр₽₴$€]|грн)|\b(?:пиши\w*|в лс|в личку|у приват|предлагаю|пропоную)\b",
                text,
            )
        )
    ):
        return "repeat_pitch"
    return None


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
