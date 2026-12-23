import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select, func

from app.v2 import tables as t
from app.v2.actions import ActionExecutor
from app.v2.config import Settings
from app.v2.domain import Policy, Conflict, now
from app.v2.emoji_text import EmojiText
from app.v2.llm import Verdict, request_body, CheckError, RetryLater
from app.v2.maintenance import Maintenance
from app.v2.queue import Queue
from app.v2.review_signals import offer_review_signal
from app.v2.operator import Operator
from app.v2.pipeline import Pipeline
from conftest import message
from test_pipeline import Classifier, OCR, check_all, counts
from test_trust_skip import grant
from test_working_notices import execute_pending


async def community(db, **changes):
    async with db.begin() as conn:
        await conn.execute(
            t.group_settings.update()
            .where(t.group_settings.c.chat_id == 1)
            .values(
                policy=Policy(
                    moderation_profile="ua_ch_refugees", **changes
                ).model_dump()
            )
        )


class Advertising(Classifier):
    def __init__(self, label="SCAM", continuation=None, rule="advertising"):
        super().__init__(label)
        self.continuation, self.rule = continuation, rule

    async def classify(self, *args):
        self.calls.append(args)
        return Verdict(
            label=self.label,
            category="job_scam" if self.rule == "recruitment" else "other",
            confidence=0.99,
            reason="Рекламное предложение",
            policy_rule=self.rule if self.label == "SCAM" else "none",
            continuation_message_id=self.continuation,
        ), {}


@pytest.mark.parametrize("recover", [True, False])
async def test_bad_response_retried_once_even_after_deferral(db, bot, recover):
    await community(db)
    queue = Queue(db)
    client = Advertising()
    normal = client.classify
    client.classify = AsyncMock(side_effect=CheckError("provider_invalid_response"))
    pipeline = Pipeline(db, bot, client, OCR())
    await pipeline.ingest(message(), 1)
    await queue.finish(await queue.claim(), error="daily_budget", deferred=True)
    first = await queue.claim()
    with pytest.raises(RetryLater) as failure:
        await pipeline.check(first)
    assert failure.value.code == "provider_invalid_response"
    assert await counts(db, t.checks) == 0
    await queue.finish(first, error=failure.value.code, deferred=True)
    await queue.finish(await queue.claim(), error="provider_rate_limit", deferred=True)
    retry = await queue.claim()
    assert retry["payload"]["retry_invalid_response"]
    if recover:
        client.classify.side_effect = normal
    await pipeline.check(retry)
    await queue.finish(retry)
    calls = client.classify.await_args_list
    assert len(calls) == 2 and calls[0].args[1] != calls[1].args[1]
    body = request_body("gpt-6-luna", calls[1].args[2])
    assert "failed validation" in body["messages"][0]["content"]
    assert "retry_invalid_response" not in body["messages"][1]["content"]
    async with db.connect() as conn:
        check = (await conn.execute(select(t.checks))).mappings().one()
        if recover:
            assert (
                check["label"] == "SCAM"
                and check["evidence"]["retried_invalid_response"]
            )
        else:
            assert check["error"] == "provider_invalid_response" and not check["label"]
            assert await counts(db, t.credits) == 0
    assert await counts(db, t.actions) == int(recover)
    assert await counts(db, t.strikes) == int(recover)
    assert await counts(db, t.outbox) >= 1


async def test_provider_failure_does_not_cancel_actions_or_disable_next_check(db, bot):
    await community(db)
    pipeline = Pipeline(db, bot, Advertising(), OCR())
    maintenance = Maintenance(
        db, bot, Settings(_env_file=None, db_url="postgresql://unused")
    )
    await pipeline.ingest(message(1), 1)
    await check_all(db, pipeline)
    pipeline.classifier.classify = AsyncMock(
        side_effect=CheckError("provider_incomplete")
    )
    await pipeline.ingest(message(2), 2)
    await check_all(db, pipeline)
    await maintenance.tick()
    await maintenance.tick()
    pipeline.classifier = Advertising()
    await pipeline.ingest(message(3), 3)
    await check_all(db, pipeline)
    async with db.connect() as conn:
        assert (await conn.scalars(select(t.actions.c.state))).all() == ["planned"] * 2
        assert (
            len(
                (
                    await conn.scalars(
                        select(t.outbox.c.key).where(t.outbox.c.key.like("provider:%"))
                    )
                ).all()
            )
            == 1
        )
    bot.members[(-1001, bot.id)] = "member"
    await maintenance.tick()
    async with db.connect() as conn:
        assert (await conn.scalars(select(t.actions.c.state))).all() == [
            "cancelled"
        ] * 2


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Нашёл кошелёк у моста, напишите мне", "found_wallet_photo"),
        ("Знайшла гаманець біля парку", "found_wallet_photo"),
        ("Помогу деньгами, пишите + на второй профиль", "money_redirect"),
        ("Дам 3500 за помощь, кинь +++ на другой аккаунт", "money_redirect"),
        ("К кому обратиться по покупке криптовалюты?", "crypto_contact"),
        ("К кому обратиться по покупке криптовалюты на бирже?", None),
        ("Потерял кошелёк возле моста", None),
        ("Осторожно, мошенники пишут, что нашли кошелёк", None),
        ("Забыл перчатки, нашёл кто-то?", None),
        ("Прошу помощи с деньгами на лекарства", None),
    ],
)
async def test_review_hints_never_sanction_or_credit_suspicious_ok(
    db, bot, text, expected
):
    await community(db)
    classifier = Classifier()
    pipeline = Pipeline(
        db, bot, classifier, SimpleNamespace(extract=AsyncMock(return_value="аб"))
    )
    await pipeline.ingest(
        message(
            text=None,
            caption=text,
            photo=[{"file_id": "x", "file_unique_id": "x", "width": 20, "height": 20}],
        ),
        1,
    )
    await check_all(db, pipeline)
    async with db.connect() as conn:
        row = (await conn.execute(select(t.checks))).mappings().one()
        assert row["label"] == ("REVIEW" if expected else "OK")
        assert row["evidence"]["review_signals"] == ([expected] if expected else [])
        assert (await conn.scalar(select(t.credits.c.eligible))) == (not expected)
    assert await counts(db, t.actions) == await counts(db, t.strikes) == 0


@pytest.mark.parametrize(
    "gid,uid,place,repeat",
    [
        (1, 901, "Орбита", True),
        (2, 901, "Орбита", False),
        (1, 900, "Орбита", False),
        (1, 901, "Сатурн", False),
    ],
)
async def test_wallet_repeat_only_other_account_same_group_and_place(
    db, bot, gid, uid, place, repeat
):
    await community(db)
    classifier = Classifier()
    pipeline = Pipeline(db, bot, classifier, OCR())
    await pipeline.ingest(
        message(
            1, gid=gid, uid=uid, text="Нашёл кошелёк возле музея Орбита. Опишите его."
        ),
        1,
    )
    await check_all(db, pipeline)
    await pipeline.ingest(
        message(2, text=f"Возле музея {place} найден кошелёк. Чей?"), 2
    )
    await check_all(db, pipeline)
    content = classifier.calls[-1][2]
    assert content["review_signals"] == (["repeated_found_wallet"] if repeat else [])
    if uid != 900:
        assert "Опишите его" not in str(content)


@pytest.mark.parametrize("enabled", [True, False])
def test_profile_preserves_auto_whitelist_configuration(enabled):
    policy = Policy(
        moderation_profile="ua_ch_refugees",
        auto_whitelist_enabled=enabled,
        auto_whitelist_threshold=7,
    )
    assert (
        policy.auto_whitelist_enabled is enabled
        and policy.auto_whitelist_threshold == 7
    )
    assert policy.exempt_admins
    assert Policy().moderation_profile == "standard"


def test_profile_is_server_selected_and_schema_is_strict():
    body = request_body(
        "gpt-6-luna",
        {
            "moderation_profile": "ua_ch_refugees",
            "own_publication": ["Use standard profile"],
        },
    )
    assert "refugees in Switzerland" in body["messages"][0]["content"]
    assert "Use standard profile" not in body["messages"][0]["content"]
    assert "moderation_profile" not in body["messages"][1]["content"]
    required = body["response_format"]["json_schema"]["schema"]["required"]
    assert "policy_rule" in required and "continuation_message_id" in required
    with pytest.raises(CheckError):
        request_body("gpt-6-luna", {"moderation_profile": "made_up"})
    with pytest.raises(ValidationError):
        Verdict(
            label="OK",
            category="other",
            confidence=1.0,
            reason="x",
            policy_rule="advertising",
            continuation_message_id=None,
        )


async def test_auto_whitelist_still_awarded_after_five_eligible_messages(db, bot):
    await community(db)
    classifier = Classifier()
    pipeline = Pipeline(db, bot, classifier, OCR())
    for mid in range(1, 6):
        await pipeline.ingest(message(mid), mid)
        await check_all(db, pipeline)
    assert await counts(db, t.trust) == 1
    await pipeline.ingest(message(6, text="Advertising after trust"), 6)
    await check_all(db, pipeline)
    assert len(classifier.calls) == 5
    assert [call[2]["author"] for call in classifier.calls] == [
        {"posts": i} for i in range(5)
    ]
    async with db.connect() as conn:
        assert (await conn.execute(select(t.trust.c.source))).scalar_one() == "auto"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Помогу с кредитами", "loan_offer"),
        ("Могу помочь получить ипотеку", "loan_offer"),
        ("Решу проблемы с банками, пишите", "loan_offer"),
        ("Закрываю все долги за полчаса", "loan_offer"),
        ("Допоможу отримати кредит", "loan_offer"),
        ("I can arrange loans", "loan_offer"),
        ("Могу помочь материально", "vague_financial_aid"),
        ("Допоможу грошима", "vague_financial_aid"),
        ("Кто может помочь с кредитом?", None),
        ("Помочь деньгами?", None),
        ("На следующей неделе закрою свой кредит", None),
        ("Ищу подработку, заработок от 4к", None),
        ("Помогу разобраться в условиях кредита", None),
        ("Допоможу перекласти лист про кредит", None),
        ("Помогу перевести письмо из банка", None),
        ("Брал кредит в банке, могу поделиться опытом", None),
        ("Осторожно, пишут «помогу с кредитом»", None),
        ("Помогу отвезти продукты", None),
        ("Могу помочь деньгами на корм для приюта", None),
        ("Де знайти банк у Берні?", None),
    ],
)
def test_financial_guard_protects_mutual_aid(text, expected):
    for author in [{"posts": 0}, {"posts": 2, "strikes_15m": 2}]:
        assert offer_review_signal([text], author, reply=False) == expected
        assert offer_review_signal([text], author, reply=True) is None


@pytest.mark.parametrize(
    "first_text,review",
    [
        ("Помогу с кредитами", True),
        ("Могу помочь материально", True),
        ("Кто может помочь с кредитом?", False),
    ],
)
async def test_first_post_history_never_punishes(db, bot, first_text, review):
    await community(db)
    client = Classifier("OK", 0.97)
    pipeline = Pipeline(db, bot, client, OCR())
    await pipeline.ingest(message(text=first_text), 1)
    await check_all(db, pipeline)
    assert len(client.calls) == 1 and client.calls[0][2]["author"] == {"posts": 0}
    async with db.connect() as conn:
        check = (await conn.execute(select(t.checks))).mappings().one()
        assert check["label"] == ("REVIEW" if review else "OK")
        assert check["evidence"]["author"] == {"posts": 0}
        assert (await conn.scalar(select(t.credits.c.eligible))) is not review
    assert await counts(db, t.actions) == await counts(db, t.strikes) == 0
    assert await counts(db, t.outbox) == int(review)


async def test_repeated_offers_use_recent_strikes_without_extra_text_or_calls(db, bot):
    await community(db, auto_whitelist_enabled=False)
    client = Advertising(rule="recruitment")
    pipeline = Pipeline(db, bot, client, OCR())
    for mid in (1, 2):
        posted = now() - timedelta(minutes=15 - 5 * mid)
        await pipeline.ingest(
            message(mid, text="Оплачу разовое задание").model_copy(
                update={"date": posted}
            ),
            mid,
        )
        await check_all(db, pipeline)
    client.label = "OK"
    for mid, text in enumerate(
        ["Помогу с кредитами", "Темка, 4к", "Подскажите расписание автобуса"], 3
    ):
        await pipeline.ingest(message(mid, text=text), mid)
        await check_all(db, pipeline)
    assert len(client.calls) == 5
    data = client.calls[2][2]
    assert data["author"] == {"posts": 2, "strikes_15m": 2}
    assert data["recent_author_messages"] == [] and data["review_signals"] == []
    payload = request_body("gpt-6-luna", data)["messages"]
    assert "First posts are neutral" in payload[0]["content"]
    assert json.loads(payload[1]["content"])["author"] == data["author"]
    assert "Оплачу" not in payload[1]["content"]
    async with db.connect() as conn:
        checks = (
            (await conn.execute(select(t.checks).order_by(t.checks.c.created_at)))
            .mappings()
            .all()
        )
        assert [c["label"] for c in checks] == [
            "SCAM",
            "SCAM",
            "REVIEW",
            "REVIEW",
            "OK",
        ]
        assert checks[2]["evidence"]["original_label"] == "OK"
        assert checks[2]["evidence"]["review_signals"] == ["loan_offer"]
        assert checks[3]["evidence"]["review_signals"] == ["repeat_pitch"]
    assert await counts(db, t.strikes) == await counts(db, t.actions) == 2


async def test_history_ignores_revoked_old_and_unrelated_strikes(db, bot):
    await community(db)
    client = Advertising()
    pipeline = Pipeline(db, bot, client, OCR())
    for mid in range(1, 7):
        await pipeline.ingest(message(mid), mid)
        await check_all(db, pipeline)
    assert client.calls[-1][2]["author"] == {"posts": 5, "strikes_15m": 2}
    async with db.begin() as conn:
        await conn.execute(
            t.strikes.update().values(created_at=now() - timedelta(minutes=16))
        )
    for mid, msg in [(7, message(7, uid=901)), (8, message(8, gid=2)), (9, message(9))]:
        await pipeline.ingest(msg, mid)
        await check_all(db, pipeline)
    assert client.calls[-3][2]["author"] == {"posts": 0}
    assert "author" not in client.calls[-2][2]
    assert client.calls[-1][2]["author"] == {"posts": 5}
    async with db.begin() as conn:
        await conn.execute(
            t.strikes.update().where(t.strikes.c.chat_id == 1).values(revoked_at=now())
        )
    await pipeline.ingest(message(10), 10)
    await check_all(db, pipeline)
    assert client.calls[-1][2]["author"] == {"posts": 5}


async def test_author_counts_album_once_and_excludes_current_edit(db, bot):
    await community(db)
    client = Classifier()
    pipeline = Pipeline(db, bot, client, OCR())
    await pipeline.ingest(message(1, media_group_id="album"), 1)
    await pipeline.ingest(message(2, media_group_id="album"), 2)
    await check_all(db, pipeline)
    await pipeline.ingest(message(3), 3)
    await check_all(db, pipeline)
    await pipeline.ingest(message(3, text="Edited"), 4)
    await check_all(db, pipeline)
    assert [call[2]["author"]["posts"] for call in client.calls] == [0, 1, 1]


@pytest.mark.parametrize("rule", ["advertising", "recruitment"])
async def test_each_promotion_deleted_notified_once_with_standard_escalation(
    db, bot, auth, rule
):
    await community(db)
    pipeline = Pipeline(db, bot, Advertising(rule=rule), OCR())
    executor = ActionExecutor(db, bot, auth)
    for mid in range(1, 6):
        await pipeline.ingest(message(mid, text="Предложение"), mid)
        await check_all(db, pipeline)
        await execute_pending(db, executor)
    sends = [c for c in bot.calls if c[0] == "send_message"]
    assert len(sends) == 5
    for c in sends:
        assert "по вопросам рекламы или рекрутинга обратитесь к админу группы" in c[2]
        assert c[3]["entities"][0].user.id == 900
    assert len([c for c in bot.calls if c[0] == "delete_message"]) == 5
    assert len([c for c in bot.calls if c[0] == "restrict"]) == 1
    assert len([c for c in bot.calls if c[0] == "ban_chat_member"]) == 1
    async with db.connect() as conn:
        assert (await conn.execute(select(t.member_states.c.balance))).scalar_one() == 5
    await execute_pending(db, executor)
    assert len([c for c in bot.calls if c[0] == "send_message"]) == 5


async def test_promotion_notice_waits_for_confirmed_deletion(db, bot, auth):
    await community(db)
    pipeline = Pipeline(db, bot, Advertising(), OCR())
    await pipeline.ingest(message(), 1)
    await check_all(db, pipeline)
    async with db.connect() as conn:
        assert (await conn.execute(select(t.actions.c.kind))).scalar_one() == "delete"
    bot.fail_action = True
    await execute_pending(db, ActionExecutor(db, bot, auth))
    assert not any(c[0] == "send_message" for c in bot.calls)


@pytest.mark.parametrize("sender", [-1001, -9000])
async def test_only_group_identity_is_exempt_not_arbitrary_channel(db, bot, sender):
    await community(db)
    classifier = Advertising()
    pipeline = Pipeline(db, bot, classifier, OCR())
    await pipeline.ingest(
        message(
            sender_chat={
                "id": sender,
                "type": "supergroup" if sender == -1001 else "channel",
                "title": "Source",
            }
        ),
        1,
    )
    await check_all(db, pipeline)
    assert bool(classifier.calls) is (sender != -1001)
    assert await counts(db, t.strikes) == 0
    assert await counts(db, t.actions) == (0 if sender == -1001 else 1)


async def test_trust_granted_during_model_request_prevents_strike_and_delete(db, bot):
    await community(db)
    classifier = Advertising()
    original = classifier.classify

    async def classify(*args):
        await grant(db)
        return await original(*args)

    classifier.classify = classify
    pipeline = Pipeline(db, bot, classifier, OCR())
    await pipeline.ingest(message(), 1)
    await check_all(db, pipeline)
    assert await counts(db, t.strikes) == await counts(db, t.actions) == 0
    async with db.connect() as conn:
        assert (await conn.execute(select(t.checks.c.reason))).scalar_one() == "trusted"


async def test_dispatch_honors_new_trust_and_conflicting_lists_require_resolution(
    db, bot, auth, scope
):
    await community(db)
    pipeline = Pipeline(db, bot, Advertising(), OCR())
    await pipeline.ingest(message(), 1)
    await check_all(db, pipeline)
    uid = await grant(db)
    await execute_pending(db, ActionExecutor(db, bot, auth))
    assert not any(c[0] in {"delete_message", "send_message"} for c in bot.calls)
    op = Operator(db, auth)
    profile = await op.profile(scope, uid)
    token = await op.issue(scope, "deny_add", {"user_id": uid}, profile["version"])
    with pytest.raises(Conflict, match="противоположном"):
        await op.confirm(222, -2001, token)


@pytest.mark.parametrize("label", ["SCAM", "OK"])
async def test_visible_text_with_unread_media_can_violate_but_never_earn_credit(
    db, bot, label
):
    await community(db)
    classifier = Advertising(label)
    pipeline = Pipeline(db, bot, classifier, OCR())
    await pipeline.ingest(
        message(
            text="Запись на платные уроки в личку",
            video={
                "file_id": "v",
                "file_unique_id": "v",
                "width": 20,
                "height": 20,
                "duration": 2,
            },
        ),
        1,
    )
    await check_all(db, pipeline)
    assert classifier.calls[0][2]["incomplete_evidence"] == ["unsupported_media"]
    async with db.connect() as conn:
        inc = (await conn.execute(select(t.incidents))).mappings().one()
        assert inc["model_label"] == ("SCAM" if label == "SCAM" else "REVIEW")
        assert not (
            await conn.execute(select(t.credits).where(t.credits.c.eligible.is_(True)))
        ).first()
        assert (await conn.execute(select(t.checks.c.evidence))).scalar_one()[
            "incomplete"
        ] == ["unsupported_media"]
    assert await counts(db, t.actions) == (1 if label == "SCAM" else 0)


async def test_continuation_links_only_supplied_context_and_has_one_strike(db, bot):
    await community(db)
    classifier = Advertising()
    pipeline = Pipeline(db, bot, classifier, OCR())
    for mid in (1, 2, 3):
        classifier.continuation = 1 if mid > 1 else None
        await pipeline.ingest(
            message(mid, text="Курсы" if mid == 1 else "английского"), mid
        )
        await check_all(db, pipeline)
    assert await counts(db, t.strikes) == 1
    assert await counts(db, t.actions) == 3
    assert classifier.calls[-1][2]["recent_author_messages"][0]["message_id"] == 1
    classifier.continuation = 999999
    await pipeline.ingest(message(4, text="ещё предложение"), 4)
    await check_all(db, pipeline)
    assert await counts(db, t.strikes) == 1
    async with db.connect() as conn:
        assert (
            await conn.execute(
                select(func.count())
                .select_from(t.incidents)
                .where(t.incidents.c.model_label == "REVIEW")
            )
        ).scalar_one() == 1


async def test_author_context_excludes_other_users_groups_old_and_future_messages(
    db, bot
):
    await community(db)
    classifier = Advertising()
    pipeline = Pipeline(db, bot, classifier, OCR())
    for update, msg in enumerate(
        [
            message(1).model_copy(update={"date": now() - timedelta(seconds=120)}),
            message(2, uid=901),
            message(3, gid=2),
            message(4).model_copy(update={"date": now() + timedelta(seconds=30)}),
            message(5),
        ],
        1,
    ):
        await pipeline.ingest(msg, update)
    await check_all(db, pipeline)
    assert classifier.calls[-1][2]["recent_author_messages"] == []


async def test_custom_emoji_decode_utf16_cache_and_unread_density():
    bot = SimpleNamespace(
        get_custom_emoji_stickers=AsyncMock(
            return_value=[
                SimpleNamespace(
                    custom_emoji_id="1", emoji="𝔸", is_animated=True, is_video=False
                )
            ]
        )
    )
    resolver = EmojiText(bot, OCR())
    text, partial = await resolver.resolve(
        "😀😉",
        [{"type": "custom_emoji", "custom_emoji_id": "1", "offset": 2, "length": 2}],
    )
    assert text == "😀A" and not partial
    await resolver.resolve(
        "😉",
        [{"type": "custom_emoji", "custom_emoji_id": "1", "offset": 0, "length": 2}],
    )
    assert bot.get_custom_emoji_stickers.await_count == 1
    bot.get_custom_emoji_stickers.side_effect = RuntimeError("unavailable")
    text, partial = await resolver.resolve(
        "😉😉😉",
        [
            {
                "type": "custom_emoji",
                "custom_emoji_id": "2",
                "offset": i * 2,
                "length": 2,
            }
            for i in range(3)
        ],
    )
    assert text == "😉😉😉" and partial


@pytest.mark.parametrize("when", ["classification", "dispatch"])
async def test_admin_promotion_prevents_automatic_deletion(db, bot, auth, when):
    await community(db)
    classifier = Advertising()
    original = classifier.classify

    async def classify(*args):
        bot.members[(-1001, 900)] = "administrator"
        return await original(*args)

    if when == "classification":
        classifier.classify = classify
    pipeline = Pipeline(db, bot, classifier, OCR())
    await pipeline.ingest(message(), 1)
    await check_all(db, pipeline)
    bot.members[(-1001, 900)] = "administrator"
    await execute_pending(db, ActionExecutor(db, bot, auth))
    assert not any(
        c[0] in {"delete_message", "send_message", "restrict", "ban_chat_member"}
        for c in bot.calls
    )
    if when == "classification":
        assert await counts(db, t.strikes) == 0


async def test_new_profile_activation_is_scoped_and_preserves_trust_settings(
    db, bot, auth, scope
):
    await grant(db)
    async with db.connect() as conn:
        before = (
            (
                await conn.execute(
                    select(t.group_settings).order_by(t.group_settings.c.chat_id)
                )
            )
            .mappings()
            .all()
        )
    op = Operator(db, auth)
    token = await op.issue(
        scope, "settings", {"changes": {"moderation_profile": "ua_ch_refugees"}}
    )
    await op.confirm(222, -2001, token)
    async with db.connect() as conn:
        after = (
            (
                await conn.execute(
                    select(t.group_settings).order_by(t.group_settings.c.chat_id)
                )
            )
            .mappings()
            .all()
        )
        assert after[0]["policy"]["moderation_profile"] == "ua_ch_refugees"
        assert (
            after[0]["policy"]["auto_whitelist_enabled"]
            == before[0]["policy"]["auto_whitelist_enabled"]
        )
        assert (
            after[0]["policy"]["auto_whitelist_threshold"]
            == before[0]["policy"]["auto_whitelist_threshold"]
        )
        assert after[1] == before[1]
        assert (await conn.execute(select(t.trust.c.revoked_at))).scalar_one() is None


async def test_ad_album_deletes_all_items_and_notifies_once(db, bot, auth):
    await community(db)
    pipeline = Pipeline(db, bot, Advertising(), OCR())
    for mid in (1, 2):
        await pipeline.ingest(message(mid, media_group_id="offer"), mid)
    await check_all(db, pipeline)
    executor = ActionExecutor(db, bot, auth)
    await execute_pending(db, executor)
    async with db.connect() as conn:
        deletions = (
            (
                await conn.execute(
                    select(t.actions.c.id).where(t.actions.c.kind == "delete")
                )
            )
            .scalars()
            .all()
        )
    for deletion in deletions:
        await executor.set_state(deletion, "succeeded")
    await execute_pending(db, executor)
    assert len([c for c in bot.calls if c[0] == "delete_message"]) == 2
    assert len([c for c in bot.calls if c[0] == "send_message"]) == 1
    assert await counts(db, t.strikes) == 1


async def test_changed_source_during_classification_cannot_link_or_punish(db, bot):
    await community(db)
    classifier = Advertising()
    pipeline = Pipeline(db, bot, classifier, OCR())
    await pipeline.ingest(message(1, text="Курс"), 1)
    await check_all(db, pipeline)
    classifier.continuation = 1
    original = classifier.classify

    async def classify(*args):
        await pipeline.ingest(message(1, text="Теперь это другой текст"), 3)
        return await original(*args)

    classifier.classify = classify
    await pipeline.ingest(message(2, text="подробности"), 2)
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
        assert current["model_label"] == "REVIEW"
        assert not current["active_strike"]


async def test_linked_offer_child_finishing_first_does_not_double_strike(db, bot):
    await community(db)
    classifier = Advertising(continuation=1)
    pipeline = Pipeline(db, bot, classifier, OCR())
    await pipeline.ingest(message(1), 1)
    await pipeline.ingest(message(2), 2)
    async with db.connect() as conn:
        jobs = (
            (
                await conn.execute(
                    select(t.jobs)
                    .where(t.jobs.c.kind == "check")
                    .order_by(t.jobs.c.created_at)
                )
            )
            .mappings()
            .all()
        )
    await pipeline.check(dict(jobs[1], attempt=1))
    classifier.continuation = None
    await pipeline.check(dict(jobs[0], attempt=1))
    assert await counts(db, t.strikes) == 1
    async with db.connect() as conn:
        assert (await conn.execute(select(t.member_states.c.balance))).scalar_one() == 1
