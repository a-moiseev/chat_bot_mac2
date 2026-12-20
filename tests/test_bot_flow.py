"""Сценарии сессии целиком: апдейты идут через Dispatcher, ответы бота
перехватывает фейковая HTTP-сессия aiogram, данные пишутся в тестовую БД."""

import itertools
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage, SendPhoto
from aiogram.types import Chat, Message, Update, User
from asgiref.sync import sync_to_async
from django.contrib.auth.models import User as DjangoUser
from django.utils import timezone

from bot.models import TelegramProfile, UserSession, UserState
from bot.services.bot_handlers import MacBot, MacStates

USER_ID = 123456789

MESSAGES = {
    "message_1": "start",
    "message_request": "request",
    "messages_card": ["card_0", "card_1", "card_2"],
    "messages_work": [f"work_{i}" for i in range(28)],
    "encouragement_words": ["cheer"],
}

ANSWERS = {
    "request": "Мой запрос",
    "request_type": "Коучинговый",
    "card_type": "День",
    "ready": "Хорошо, я готов/а",
    "feelengs": "чувства",
    "views": "вижу дом",
    "nice_character": "кот",
    "unlike_character": "пес",
    "characters_feelings": "им грустно",
    "whats_happening": "дождь",
    "like_this": "похоже",
}

# Ответы от /start до шага work_result_5 включительно
SESSION = [
    "/start",
    ANSWERS["request"],
    ANSWERS["request_type"],
    ANSWERS["card_type"],
    ANSWERS["ready"],
    ANSWERS["feelengs"],
    ANSWERS["views"],
    ANSWERS["nice_character"],
    ANSWERS["unlike_character"],
    ANSWERS["characters_feelings"],
    ANSWERS["whats_happening"],
    ANSWERS["like_this"],
    "OK",
    "чувствую",
    "сделаю",
    "подсказка",
]


class FakeSession(BaseSession):
    """Вместо запросов к Telegram запоминает отправленные методы"""

    def __init__(self):
        super().__init__()
        self.requests = []

    async def make_request(self, bot, method, timeout=None):
        self.requests.append(method)
        chat_id = getattr(method, "chat_id", USER_ID)
        return Message(
            message_id=len(self.requests),
            date=datetime.now(),
            chat=Chat(id=chat_id, type="private"),
        )

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def close(self):
        pass


class Harness:
    def __init__(self, mac_bot):
        self.mac_bot = mac_bot
        self.session = mac_bot.bot.session
        self._ids = itertools.count(1)

    async def send(self, text, user_id=USER_ID):
        """Отправить боту текст, вернуть методы, которыми он ответил"""
        sent_before = len(self.session.requests)
        update_id = next(self._ids)
        update = Update(
            update_id=update_id,
            message=Message(
                message_id=update_id,
                date=datetime.now(),
                chat=Chat(id=user_id, type="private"),
                from_user=User(
                    id=user_id, is_bot=False, first_name="Anna", username="anna"
                ),
                text=text,
            ),
        )
        await self.mac_bot.dp.feed_update(self.mac_bot.bot, update)
        return self.session.requests[sent_before:]

    async def send_all(self, texts, user_id=USER_ID):
        sent = []
        for text in texts:
            sent += await self.send(text, user_id)
        return sent

    def context(self, user_id=USER_ID):
        return self.mac_bot.dp.fsm.get_context(
            self.mac_bot.bot, chat_id=user_id, user_id=user_id
        )

    async def state(self, user_id=USER_ID):
        return await self.context(user_id).get_state()


def texts(methods):
    return [
        m.text if isinstance(m, SendMessage) else m.caption
        for m in methods
        if isinstance(m, (SendMessage, SendPhoto))
    ]


@pytest.fixture
def cards(settings, tmp_path):
    """Колоды без реальных картинок: 15 дневных и 3 ночные карты"""
    settings.MEDIA_ROOT = tmp_path
    for folder, count in (("day", 15), ("night", 3)):
        path = tmp_path / "images" / folder
        path.mkdir(parents=True)
        for number in range(1, count + 1):
            (path / f"{number:05}.jpg").touch()
    return tmp_path / "images"


@pytest.fixture
def harness(settings, monkeypatch, cards, free_subscription):
    settings.TELEGRAM_BOT_TOKEN = "42:TEST-TOKEN"
    settings.MASTER_NAME = "master"
    monkeypatch.delenv("USE_REDIS", raising=False)
    with patch.object(MacBot, "_load_config", return_value=MESSAGES):
        mac_bot = MacBot()
    mac_bot.bot.session = FakeSession()
    mac_bot.send_reminder = AsyncMock()
    return Harness(mac_bot)


async def sessions_of(user_id=USER_ID):
    return await sync_to_async(list)(
        UserSession.objects.filter(telegram_profile__telegram_id=user_id).order_by(
            "started_at"
        )
    )


async def state_names(user_id=USER_ID):
    return await sync_to_async(list)(
        UserState.objects.filter(telegram_profile__telegram_id=user_id)
        .order_by("id")
        .values_list("state_type__state_name", flat=True)
    )


async def add_sessions_today(user_id, count):
    profile = await sync_to_async(TelegramProfile.objects.get)(telegram_id=user_id)
    for number in range(count):
        await sync_to_async(UserSession.objects.create)(
            telegram_profile=profile,
            request_text="r",
            request_type="коучинговый",
            card_type="день",
            card_number=number + 1,
        )


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
class TestSessionFlow:
    async def test_start_creates_user_and_asks_request(self, harness):
        sent = await harness.send("/start")

        assert texts(sent) == ["start"]
        assert await harness.state() == MacStates.get_request.state
        profile = await sync_to_async(
            TelegramProfile.objects.select_related("current_subscription").get
        )(telegram_id=USER_ID)
        assert profile.username == "anna"
        assert profile.current_subscription.code == "free"

    async def test_full_session(self, harness, cards):
        sent = await harness.send_all(SESSION)
        sent += await harness.send("Да")

        sent_texts = texts(sent)
        work = MESSAGES["messages_work"]
        assert sent_texts[:5] == ["start", "request", "card_0", "card_1", "card_2"]
        # Итоговая сводка повторяет запрос и все ответы пользователя по порядку
        summary_start = sent_texts.index(work[20]) + 1
        summary_end = sent_texts.index(work[21])
        assert sent_texts[summary_start:summary_end] == [
            ANSWERS[key]
            for key in (
                "request", "feelengs", "views", "nice_character", "unlike_character",
                "characters_feelings", "whats_happening", "like_this",
            )
        ]
        assert sent_texts[-3:] == [work[25], "cheer", work[27]]
        assert work[26] not in sent_texts

        photo = next(m for m in sent if isinstance(m, SendPhoto))
        assert photo.caption == work[2]
        assert photo.photo.path.startswith(str(cards / "day"))

        button = sent[-1].reply_markup.inline_keyboard[0][0]
        assert button.url == "https://t.me/master"

        [session] = await sessions_of()
        assert session.request_text == ANSWERS["request"]
        assert session.request_type == "коучинговый"
        assert session.card_type == "день"
        assert photo.photo.path.endswith(f"{session.card_number:05}.jpg")
        assert session.completed_at is not None

        names = await state_names()
        assert names[0] == "MacStates:get_request"
        assert names[-2:] == ["MacStates:work_result_5", "MacStates:work_finish"]
        assert names.count("MacStates:work_1") == 1
        harness.mac_bot.send_reminder.assert_awaited_once()

    async def test_answer_no_gets_other_finale(self, harness):
        await harness.send_all(SESSION)
        sent_texts = texts(await harness.send("Нет"))

        work = MESSAGES["messages_work"]
        assert sent_texts[0] == work[26]
        assert work[25] not in sent_texts

    async def test_session_is_created_only_when_card_is_drawn(self, harness):
        await harness.send_all(SESSION[:4])
        assert await harness.state() == MacStates.work_1.state
        assert await sessions_of() == []

        await harness.send(ANSWERS["ready"])
        assert await harness.state() == MacStates.work_2.state
        [session] = await sessions_of()
        assert session.completed_at is None

    async def test_unknown_request_type_is_ignored(self, harness):
        await harness.send_all(SESSION[:2])

        sent = await harness.send("Не знаю")

        assert sent == []
        assert await harness.state() == MacStates.chose_request_type.state

    async def test_unknown_card_type_is_ignored(self, harness):
        await harness.send_all(SESSION[:3])

        sent = await harness.send("Вечер")

        assert sent == []
        assert await harness.state() == MacStates.chose_card_type.state

    async def test_text_without_session_is_ignored(self, harness):
        assert await harness.send("Привет") == []

    @pytest.mark.xfail(
        strict=True,
        reason="process_result_5 не переводит FSM в work_finish: любое следующее "
        "сообщение повторяет финал и снова пишет work_finish",
    )
    async def test_message_after_finish_does_not_replay_finale(self, harness):
        await harness.send_all(SESSION)
        await harness.send("Да")

        assert await harness.send("спасибо") == []


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
class TestSessionLimits:
    async def test_free_user_blocked_after_one_session(self, harness):
        await harness.send_all(SESSION)
        await harness.send("Да")

        sent_texts = texts(await harness.send("/start"))

        assert len(sent_texts) == 1
        assert "дневной лимит (1 сессия)" in sent_texts[0]
        assert "/subscribe" in sent_texts[0]
        assert len(await sessions_of()) == 1

    async def test_blocked_start_does_not_restart_dialog(self, harness):
        await harness.send("/start")
        await add_sessions_today(USER_ID, 1)
        await harness.context().set_state(None)

        await harness.send("/start")

        assert await harness.state() is None

    async def test_restart_is_free_until_card_drawn(self, harness):
        await harness.send_all(SESSION[:4])

        sent_texts = texts(await harness.send("/start"))

        assert sent_texts == ["start"]
        assert await harness.state() == MacStates.get_request.state

    async def test_premium_user_limit_message(self, harness, subscribed_profile):
        user_id = subscribed_profile.telegram_id
        await add_sessions_today(user_id, 3)

        sent_texts = texts(await harness.send("/start", user_id))

        assert "дневной лимит (3 сессии)" in sent_texts[0]
        assert "Возвращайтесь завтра" in sent_texts[0]
        assert "/subscribe" not in sent_texts[0]

    async def test_premium_user_has_three_sessions(self, harness, subscribed_profile):
        user_id = subscribed_profile.telegram_id
        await add_sessions_today(user_id, 2)

        assert texts(await harness.send("/start", user_id)) == ["start"]

    @pytest.mark.xfail(
        strict=True,
        reason="лимиты берутся из current_subscription без проверки срока: истекшая "
        "или отмененная премиум-подписка продолжает давать 3 сессии и всю колоду",
    )
    async def test_expired_premium_falls_back_to_free_limit(
        self, harness, expired_profile
    ):
        user_id = expired_profile.telegram_id
        await add_sessions_today(user_id, 1)

        sent_texts = texts(await harness.send("/start", user_id))

        assert "дневной лимит" in sent_texts[0]

    async def test_staff_bypasses_limit(self, harness):
        # add_user привязывает профиль к Django-пользователю tg_<id>,
        # поэтому staff ставится именно ему
        user_id = 555666777
        await harness.send("/start", user_id)
        await sync_to_async(DjangoUser.objects.filter(username=f"tg_{user_id}").update)(
            is_staff=True
        )
        await add_sessions_today(user_id, 5)

        assert texts(await harness.send("/start", user_id)) == ["start"]
        assert await harness.state(user_id) == MacStates.get_request.state

    async def test_sessions_from_yesterday_do_not_count(self, harness):
        await harness.send("/start")
        await add_sessions_today(USER_ID, 1)
        await sync_to_async(UserSession.objects.update)(
            started_at=timezone.now() - timedelta(days=2)
        )

        assert texts(await harness.send("/start")) == ["start"]


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
class TestCardChoice:
    """randint подменяется на «верхнюю границу», чтобы проверить диапазон карт"""

    async def draw(self, harness, card_type, user_id=USER_ID):
        steps = SESSION[:3] + [card_type, ANSWERS["ready"]]
        with patch(
            "bot.services.bot_handlers.random.randint", side_effect=lambda a, b: b
        ) as randint:
            sent = await harness.send_all(steps, user_id)
        randint.assert_called_once()
        assert randint.call_args.args[0] == 1
        return next(m for m in sent if isinstance(m, SendPhoto))

    async def test_free_user_limited_to_first_cards(self, harness, cards):
        photo = await self.draw(harness, "День")

        assert photo.photo.path == str(cards / "day" / "00010.jpg")
        [session] = await sessions_of()
        assert session.card_number == 10

    async def test_premium_user_gets_whole_deck(
        self, harness, cards, subscribed_profile
    ):
        user_id = subscribed_profile.telegram_id
        photo = await self.draw(harness, "День", user_id)

        assert photo.photo.path == str(cards / "day" / "00015.jpg")

    async def test_small_deck_caps_free_limit(self, harness, cards):
        photo = await self.draw(harness, "Ночь")

        assert photo.photo.path == str(cards / "night" / "00003.jpg")
        [session] = await sessions_of()
        assert session.card_type == "ночь"
