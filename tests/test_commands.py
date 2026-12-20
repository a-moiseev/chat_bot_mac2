import sqlite3
from datetime import timedelta
from io import StringIO
from unittest.mock import AsyncMock, patch

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from bot.models import BotHeartbeat, StateType, Subscription, TelegramProfile, UserState
from bot.services import heartbeat


def run(name, *args):
    out, err = StringIO(), StringIO()
    call_command(name, *args, stdout=out, stderr=err)
    return out.getvalue(), err.getvalue()


@pytest.mark.django_db
class TestCreateSubscriptions:
    def test_creates_plans(self):
        out, _ = run("create_subscriptions")

        plans = {s.code: s for s in Subscription.objects.all()}
        assert set(plans) == {"free", "monthly", "yearly"}
        assert (plans["free"].daily_sessions_limit, plans["free"].cards_limit) == (1, 10)
        assert plans["monthly"].cards_limit is None
        assert plans["monthly"].duration_days == 30
        assert plans["yearly"].duration_days == 365
        assert all(plan.is_active for plan in plans.values())
        assert "Создано: 3, Пропущено: 0" in out

    def test_rerun_keeps_existing_plans(self, free_subscription):
        # Цены и лимиты, поправленные в админке, повторный запуск не трогает
        Subscription.objects.filter(code="free").update(daily_sessions_limit=2)

        run("create_subscriptions")
        out, _ = run("create_subscriptions")

        assert Subscription.objects.count() == 3
        assert Subscription.objects.get(code="free").daily_sessions_limit == 2
        assert "Создано: 0, Пропущено: 3" in out


@pytest.mark.django_db
class TestHealthcheckBot:
    def test_alive(self):
        now = timezone.now()
        BotHeartbeat.objects.create(name=heartbeat.LOOP, beat_at=now)
        BotHeartbeat.objects.create(name=heartbeat.TELEGRAM, beat_at=now)

        out, _ = run("healthcheck_bot")

        assert out.startswith("ok:")

    def test_stale_exits_with_error(self):
        now = timezone.now()
        stale = now - timedelta(seconds=heartbeat.LOOP_STALE_SECONDS + 1)
        BotHeartbeat.objects.create(name=heartbeat.LOOP, beat_at=stale)
        BotHeartbeat.objects.create(name=heartbeat.TELEGRAM, beat_at=now)
        err = StringIO()

        with pytest.raises(SystemExit) as exit_info:
            call_command("healthcheck_bot", stdout=StringIO(), stderr=err)

        assert exit_info.value.code == 1
        assert "loop" in err.getvalue()

    def test_no_heartbeat_exits_with_error(self):
        with pytest.raises(SystemExit) as exit_info:
            call_command("healthcheck_bot", stdout=StringIO(), stderr=StringIO())

        assert exit_info.value.code == 1


class TestRunbot:
    @pytest.fixture
    def mac_bot(self):
        with patch("bot.management.commands.runbot.MacBot") as cls, patch(
            "bot.management.commands.runbot.logging.basicConfig"
        ):
            cls.return_value.start = AsyncMock()
            yield cls.return_value

    def test_starts_bot(self, mac_bot):
        out, _ = run("runbot")

        mac_bot.start.assert_awaited_once()
        assert "polling" in out

    def test_ctrl_c_stops_quietly(self, mac_bot):
        mac_bot.start.side_effect = KeyboardInterrupt

        out, _ = run("runbot")

        assert "остановлен" in out

    def test_crash_is_reported_and_reraised(self, mac_bot):
        mac_bot.start.side_effect = RuntimeError("bad token")
        out = StringIO()

        with pytest.raises(RuntimeError):
            call_command("runbot", stdout=out)

        assert "bad token" in out.getvalue()


@pytest.fixture
def old_db(tmp_path):
    """База старого mac_bot: 2 пользователя, 2 типа состояний, 3 перехода"""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE users (user_id INTEGER, username TEXT, full_name TEXT,
                            created_at TEXT, last_start TEXT);
        CREATE TABLE state_types (id INTEGER, state_name TEXT, description TEXT,
                                  created_at TEXT);
        CREATE TABLE user_states (id INTEGER, user_id INTEGER, state_type_id INTEGER,
                                  created_at TEXT);
        INSERT INTO users VALUES
            (1001, 'anna', 'Анна Петрова', '2024-01-10 10:00:00', '2024-02-01 09:30:00.5'),
            (1002, NULL, NULL, NULL, 'garbage');
        INSERT INTO state_types VALUES
            (1, 'MacStates:work_1', 'Начало', '2024-01-01'),
            (2, 'MacStates:work_finish', 'Конец', '2024-01-01');
        INSERT INTO user_states VALUES
            (1, 1001, 1, '2024-01-10 10:05:00'),
            (2, 1001, 2, '2024-01-10 10:35:00'),
            (3, 9999, 1, '2024-01-11 10:00:00');
        """
    )
    conn.close()
    return str(path)


@pytest.mark.django_db
class TestMigrateFromOldDb:
    def test_dry_run_writes_nothing(self, old_db):
        out, _ = run("migrate_from_old_db", "--source", old_db, "--dry-run")

        assert "Пользователей: 2" in out
        assert "anna" in out
        assert TelegramProfile.objects.count() == 0
        assert StateType.objects.count() == 0

    def test_migrates_users_and_states(self, old_db):
        out, _ = run("migrate_from_old_db", "--source", old_db)

        anna = TelegramProfile.objects.get(telegram_id=1001)
        assert (anna.username, anna.first_name, anna.last_name) == (
            "anna", "Анна", "Петрова",
        )
        assert anna.user.username == "tg_1001"
        assert anna.last_request_time.date().isoformat() == "2024-02-01"
        assert TelegramProfile.objects.get(telegram_id=1002).username == "user_1002"
        assert list(
            UserState.objects.filter(telegram_profile=anna)
            .order_by("id")
            .values_list("state_type__state_name", flat=True)
        ) == ["MacStates:work_1", "MacStates:work_finish"]
        # переход пользователя, которого нет в старой базе, пропущен
        assert UserState.objects.count() == 2
        assert "пользователь 9999 не найден" in out

    def test_rerun_does_not_duplicate_users(self, old_db):
        run("migrate_from_old_db", "--source", old_db)
        out, _ = run("migrate_from_old_db", "--source", old_db)

        assert TelegramProfile.objects.count() == 2
        assert StateType.objects.count() == 2
        assert "Мигрировано пользователей: 0" in out

    def test_keeps_original_dates(self, old_db):
        run("migrate_from_old_db", "--source", old_db)

        anna = TelegramProfile.objects.get(telegram_id=1001)
        assert timezone.localtime(anna.created_at).date().isoformat() == "2024-01-10"
        work_1 = StateType.objects.get(state_name="MacStates:work_1")
        assert timezone.localtime(work_1.created_at).date().isoformat() == "2024-01-01"
        assert [
            timezone.localtime(s.created_at).strftime("%Y-%m-%d %H:%M")
            for s in UserState.objects.filter(telegram_profile=anna).order_by("id")
        ] == ["2024-01-10 10:05", "2024-01-10 10:35"]

    def test_missing_tables(self, tmp_path):
        with pytest.raises(CommandError, match="no such table"):
            run("migrate_from_old_db", "--source", str(tmp_path / "empty.db"))
