import pytest
from django.contrib.auth.models import User as DjangoUser
from django.utils import timezone
from freezegun import freeze_time

from bot.models import StateType, TelegramProfile, UserState


@pytest.mark.django_db
class TestTelegramProfile:
    """Тесты для модели TelegramProfile"""

    def test_telegram_id_unique(self, django_user):
        """telegram_id должен быть уникальным"""
        TelegramProfile.objects.create(
            user=django_user,
            telegram_id=123456789,
            username="user1"
        )
        other_user = DjangoUser.objects.create_user(username="other")
        with pytest.raises(Exception):
            TelegramProfile.objects.create(
                user=other_user,
                telegram_id=123456789,
                username="user2"
            )

    def test_is_subscribed_free(self, telegram_profile):
        """is_subscribed = True для бесплатного тарифа"""
        # telegram_profile уже имеет free подписку из фикстуры
        assert telegram_profile.current_subscription.code == 'free'
        assert telegram_profile.is_subscribed is True

    def test_is_subscribed_no_subscription(self, django_user):
        """is_subscribed = False если нет подписки"""
        profile = TelegramProfile.objects.create(
            user=django_user,
            telegram_id=999888777,
            current_subscription=None
        )
        assert profile.is_subscribed is False

    def test_is_subscribed_active_future(self, subscribed_profile):
        """is_subscribed = True если премиум и дата в будущем"""
        assert subscribed_profile.current_subscription.code == 'monthly'
        assert subscribed_profile.subscription_expires_at > timezone.now()
        assert subscribed_profile.is_subscribed is True

    def test_is_subscribed_expired(self, expired_profile):
        """is_subscribed = False если премиум подписка истекла"""
        assert expired_profile.current_subscription.code == 'monthly'
        assert expired_profile.subscription_expires_at < timezone.now()
        assert expired_profile.is_subscribed is False

    @freeze_time("2025-01-15 12:00:00")
    def test_is_subscribed_exact_moment(self, django_user, premium_subscription):
        """Проверка граничного случая - точный момент истечения"""
        exact_time = timezone.now()
        profile = TelegramProfile.objects.create(
            user=django_user,
            telegram_id=555666777,
            current_subscription=premium_subscription,
            subscription_expires_at=exact_time
        )
        assert profile.is_subscribed is False

    def test_active_premium_limits(self, subscribed_profile):
        assert subscribed_profile.is_paid is True
        assert subscribed_profile.get_daily_session_limit() == 3
        assert subscribed_profile.get_available_card_count() is None

    def test_expired_premium_falls_back_to_free_limits(
        self, expired_profile, free_subscription
    ):
        assert expired_profile.is_paid is False
        assert expired_profile.get_daily_session_limit() == 1
        assert expired_profile.get_available_card_count() == 10

    def test_free_plan_is_not_paid(self, telegram_profile):
        assert telegram_profile.is_paid is False

    def test_limits_without_any_plan(self, django_user):
        profile = TelegramProfile.objects.create(user=django_user, telegram_id=1)
        assert profile.is_paid is False
        assert profile.get_daily_session_limit() == 1
        assert profile.get_available_card_count() == 10


@pytest.mark.django_db
class TestStateType:
    """Тесты для модели StateType"""

    def test_state_name_unique(self):
        """state_name должен быть уникальным"""
        StateType.objects.create(state_name="work_1")
        with pytest.raises(Exception):
            StateType.objects.create(state_name="work_1")


@pytest.mark.django_db
class TestUserState:
    """Тесты для модели UserState"""

    def test_cascade_delete_profile(self, telegram_profile, state_type):
        """Удаление profile удаляет user_states (CASCADE)"""
        UserState.objects.create(
            telegram_profile=telegram_profile,
            state_type=state_type
        )
        profile_id = telegram_profile.id
        telegram_profile.delete()
        assert UserState.objects.filter(telegram_profile_id=profile_id).count() == 0

    def test_protect_delete_state_type(self, telegram_profile, state_type):
        """Удаление StateType с user_states вызывает ошибку (PROTECT)"""
        UserState.objects.create(
            telegram_profile=telegram_profile,
            state_type=state_type
        )
        with pytest.raises(Exception):
            state_type.delete()
