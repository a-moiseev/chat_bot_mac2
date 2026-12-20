import asyncio
import itertools
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from django.utils import timezone

from bot.models import BotHeartbeat
from bot.services import heartbeat


@pytest.fixture
def alive_bot(db):
    """Бот только что отчитался обоими пульсами"""
    now = timezone.now()
    BotHeartbeat.objects.create(name=heartbeat.LOOP, beat_at=now)
    BotHeartbeat.objects.create(name=heartbeat.TELEGRAM, beat_at=now)


def test_healthz_ok(client, db):
    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_healthz_bot_ok(client, alive_bot):
    response = client.get("/healthz/bot")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_healthz_bot_without_heartbeat(client, db):
    response = client.get("/healthz/bot")

    assert response.status_code == 503
    assert response.json()["status"] == "unhealthy"


def test_healthz_bot_stale_loop(client, alive_bot):
    stale = timezone.now() - timedelta(seconds=heartbeat.LOOP_STALE_SECONDS + 1)
    BotHeartbeat.objects.filter(name=heartbeat.LOOP).update(beat_at=stale)

    response = client.get("/healthz/bot")

    assert response.status_code == 503
    assert any("loop" in problem for problem in response.json()["problems"])


def test_healthz_bot_stale_telegram_only(client, alive_bot):
    # процесс бота жив, но связь с Telegram потеряна
    stale = timezone.now() - timedelta(seconds=heartbeat.TELEGRAM_STALE_SECONDS + 1)
    BotHeartbeat.objects.filter(name=heartbeat.TELEGRAM).update(beat_at=stale)

    response = client.get("/healthz/bot")

    assert response.status_code == 503
    assert all("telegram" in problem for problem in response.json()["problems"])


def test_beat_keeps_one_row_per_subsystem(db):
    heartbeat._write(heartbeat.LOOP, timezone.now())
    heartbeat._write(heartbeat.LOOP, timezone.now())

    assert BotHeartbeat.objects.filter(name=heartbeat.LOOP).count() == 1


async def run_heartbeat(bot, iterations, monotonic=None):
    """Прогнать цикл пульса `iterations` раз: выход - CancelledError из sleep"""
    sleeps = [None] * (iterations - 1) + [asyncio.CancelledError()]
    # monotonic подменяется только у модуля пульса, event loop идет по настоящим часам
    monotonic = monotonic or itertools.repeat(1000.0)
    with patch.object(
        heartbeat.asyncio, "sleep", new_callable=AsyncMock, side_effect=sleeps
    ) as sleep, patch.object(heartbeat, "time") as clock:
        clock.monotonic.side_effect = monotonic
        with pytest.raises(asyncio.CancelledError):
            await heartbeat.run(bot)
    sleep.assert_awaited_with(heartbeat.LOOP_INTERVAL_SECONDS)


def beat_names():
    return set(BotHeartbeat.objects.values_list("name", flat=True))


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
class TestHeartbeatRun:
    async def test_first_tick_beats_loop_and_telegram(self):
        bot = MagicMock(get_me=AsyncMock())

        await run_heartbeat(bot, iterations=1)

        bot.get_me.assert_awaited_once()
        assert await sync_to_async(beat_names)() == {heartbeat.LOOP, heartbeat.TELEGRAM}
        ok, _ = await sync_to_async(heartbeat.check)()
        assert ok

    async def test_get_me_not_repeated_within_interval(self):
        bot = MagicMock(get_me=AsyncMock())
        interval = heartbeat.TELEGRAM_INTERVAL_SECONDS

        # тик 1: getMe и запомнили время; тик 2: интервал не прошел; тик 3: прошел
        await run_heartbeat(
            bot,
            iterations=3,
            monotonic=[1000, 1000, 1000 + interval - 1, 1000 + interval, 1000 + interval],
        )

        assert bot.get_me.await_count == 2

    async def test_telegram_failure_keeps_loop_beat(self):
        bot = MagicMock(get_me=AsyncMock(side_effect=RuntimeError("401 Unauthorized")))

        await run_heartbeat(bot, iterations=2, monotonic=[1000, 1001])

        # без успешного getMe интервал не начинается: повтор на следующем тике
        assert bot.get_me.await_count == 2
        assert await sync_to_async(beat_names)() == {heartbeat.LOOP}
        ok, details = await sync_to_async(heartbeat.check)()
        assert not ok
        assert details["problems"] == ["telegram: пульса нет, бот не отвечает"]

    async def test_error_does_not_stop_loop(self):
        bot = MagicMock(get_me=AsyncMock())
        with patch.object(
            heartbeat, "beat", new_callable=AsyncMock,
            side_effect=[RuntimeError("database is locked"), None, None],
        ) as beat:
            await run_heartbeat(bot, iterations=2)

        assert [c.args[0] for c in beat.await_args_list] == [
            heartbeat.LOOP, heartbeat.LOOP, heartbeat.TELEGRAM,
        ]

    async def test_cancel_during_get_me_propagates(self):
        bot = MagicMock(get_me=AsyncMock(side_effect=asyncio.CancelledError()))

        with patch.object(heartbeat, "time") as clock:
            clock.monotonic.return_value = 1000.0
            with pytest.raises(asyncio.CancelledError):
                await heartbeat.run(bot)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_beat_writes_current_time():
    before = timezone.now()

    await heartbeat.beat(heartbeat.LOOP)

    beat_at = await sync_to_async(heartbeat.read)(heartbeat.LOOP)
    assert before <= beat_at <= timezone.now()
