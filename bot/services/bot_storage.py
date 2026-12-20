import logging
from datetime import timedelta
from typing import Optional

from asgiref.sync import sync_to_async
from django.contrib.auth.models import User as DjangoUser
from django.db.models import Max
from django.db.models.functions import Coalesce
from django.utils import timezone

from bot.models import (
    Payment,
    StateType,
    Subscription,
    TelegramProfile,
    UserSession,
    UserState,
)

logger = logging.getLogger("mac_bot")


class DjangoStorage:
    """Класс для работы с БД через Django ORM вместо SQLAlchemy"""

    async def init_db(self):
        """Инициализация базы данных - для Django не требуется, миграции уже создали таблицы"""
        pass

    @sync_to_async
    def add_user(self, user_id: int, username: Optional[str], full_name: str) -> None:
        """Добавление или обновление пользователя Telegram"""
        try:
            profile = TelegramProfile.objects.filter(telegram_id=user_id).first()
            created = profile is None
            if created:
                django_user, _ = DjangoUser.objects.get_or_create(
                    username=f"tg_{user_id}",
                    defaults={"first_name": full_name[:30] if full_name else ""},
                )
                profile = TelegramProfile.objects.create(
                    telegram_id=user_id,
                    user=django_user,
                    username=username or "",
                    first_name=full_name or "",
                )
            else:
                # Привязку к Django-пользователю не трогаем: профиль могли
                # связать с другим аккаунтом, например со staff
                profile.username = username or ""
                profile.first_name = full_name or ""
                profile.save(update_fields=["username", "first_name", "updated_at"])

            # Если нет подписки, назначаем free
            if not profile.current_subscription:
                free_subscription = Subscription.objects.get(code="free")
                profile.current_subscription = free_subscription
                profile.save()
                logger.info(f"Assigned free subscription to user {user_id}")

            if not created:
                logger.info(f"User updated: {username} (ID: {user_id})")
            else:
                logger.info(f"New user created: {username} (ID: {user_id})")

        except Exception as e:
            logger.error(f"Ошибка добавления пользователя: {e}")
            raise

    @sync_to_async
    def get_user(self, user_id: int) -> Optional[TelegramProfile]:
        """Получение пользователя Telegram по ID"""
        try:
            return TelegramProfile.objects.select_related("user").get(
                telegram_id=user_id
            )
        except TelegramProfile.DoesNotExist:
            return None
        except Exception as e:
            logger.error(f"Ошибка получения пользователя: {e}")
            raise

    @sync_to_async
    def add_user_state(
        self, user_id: int, state_name: str, description: Optional[str] = None
    ) -> None:
        """Добавление состояния пользователя"""
        try:
            # Получаем или создаем тип состояния
            state_type, created = StateType.objects.get_or_create(
                state_name=state_name, defaults={"description": description}
            )

            # Получаем профиль пользователя
            try:
                profile = TelegramProfile.objects.get(telegram_id=user_id)
            except TelegramProfile.DoesNotExist:
                logger.warning(f"User {user_id} not found for adding state")
                return

            # Создаем запись состояния пользователя
            UserState.objects.create(telegram_profile=profile, state_type=state_type)

        except Exception as e:
            logger.error(f"Ошибка добавления состояния пользователя: {e}")
            raise

    @sync_to_async
    def is_staff(self, user_id: int) -> bool:
        """Проверка, является ли пользователь staff"""
        try:
            profile = TelegramProfile.objects.select_related("user").get(
                telegram_id=user_id
            )
            return profile.user.is_staff
        except TelegramProfile.DoesNotExist:
            return False
        except Exception as e:
            logger.error(f"Ошибка проверки is_staff: {e}")
            return False

    @sync_to_async
    def get_statistics(self, days: int = 7) -> dict:
        """Статистика за последние `days` дней и за такой же период до них"""
        try:
            now = timezone.now()
            period_start = now - timedelta(days=days)
            prev_start = period_start - timedelta(days=days)

            def period(since, until):
                sessions = UserSession.objects.filter(
                    started_at__gte=since, started_at__lt=until
                )
                return {
                    "new_users": TelegramProfile.objects.filter(
                        created_at__gte=since, created_at__lt=until
                    ).count(),
                    "active_users": sessions.values("telegram_profile")
                    .distinct()
                    .count(),
                    "started": sessions.count(),
                    "completed": sessions.filter(completed_at__isnull=False).count(),
                }

            return {
                "days": days,
                "current": period(period_start, now),
                "previous": period(prev_start, period_start),
                "stuck": self._stuck_states(period_start, now),
                "abandoned_payments": self._abandoned_payments(period_start),
                "total_users": TelegramProfile.objects.count(),
                # UserSession появилась позже UserState, поэтому за всё время
                # считаем по переходам: work_1 - карта выдана, work_finish - конец
                "total_sessions": UserState.objects.filter(
                    state_type__state_name__endswith=":work_1"
                ).count(),
                "total_completed": UserState.objects.filter(
                    state_type__state_name__endswith=":work_finish"
                ).count(),
            }

        except Exception as e:
            logger.error(f"Ошибка получения статистики: {e}")
            raise

    @staticmethod
    def _stuck_states(since, until) -> dict:
        """Последний отвеченный шаг каждой незавершенной сессии периода.

        Переход пишется, когда пользователь ответил на шаг, поэтому застрял он
        на следующем. Сессия создается сразу после ответа на work_1: если после
        старта переходов нет, последним отвеченным считаем work_1.
        Сессии моложе часа не считаем: они, скорее всего, еще идут.
        """
        unfinished = UserSession.objects.filter(
            started_at__gte=since,
            started_at__lt=min(until, timezone.now() - timedelta(hours=1)),
            completed_at__isnull=True,
        )
        counts = {}
        for session in unfinished:
            next_start = (
                UserSession.objects.filter(
                    telegram_profile_id=session.telegram_profile_id,
                    started_at__gt=session.started_at,
                )
                .order_by("started_at")
                .values_list("started_at", flat=True)
                .first()
            )
            states = UserState.objects.filter(
                telegram_profile_id=session.telegram_profile_id,
                created_at__gte=session.started_at,
            )
            if next_start:
                states = states.filter(created_at__lt=next_start)
            last = (
                states.order_by("-created_at")
                .values_list("state_type__state_name", flat=True)
                .first()
            )
            name = last.split(":")[-1] if last else "work_1"
            counts[name] = counts.get(name, 0) + 1
        return counts

    @staticmethod
    def _abandoned_payments(since) -> int:
        """Люди, открывшие оплату за период и так ничего и не оплатившие"""
        paid = Payment.objects.filter(
            status="success", created_at__gte=since
        ).values("telegram_profile")
        return (
            Payment.objects.filter(
                status__in=["pending", "failed", "cancelled"], created_at__gte=since
            )
            .exclude(telegram_profile__in=paid)
            .values("telegram_profile")
            .distinct()
            .count()
        )

    @sync_to_async
    def get_recent_users(self, days: int = 7, limit: int = 20) -> dict:
        """Пользователи, активные за последние `days` дней, свежие первыми"""
        since = timezone.now() - timedelta(days=days)
        profiles = (
            TelegramProfile.objects.annotate(
                last_seen=Coalesce(Max("states__created_at"), "created_at")
            )
            .filter(last_seen__gte=since)
            .select_related("current_subscription")
            .order_by("-last_seen")
        )
        users = []
        for profile in profiles[:limit]:
            sessions = profile.sessions.filter(started_at__gte=since)
            last_state = (
                profile.states.order_by("-created_at")
                .values_list("state_type__state_name", flat=True)
                .first()
            )
            users.append(
                {
                    "telegram_id": profile.telegram_id,
                    "username": profile.username,
                    "first_name": profile.first_name,
                    "last_seen": profile.last_seen,
                    "is_new": profile.created_at >= since,
                    "is_paid": profile.is_paid,
                    "started": sessions.count(),
                    "completed": sessions.filter(completed_at__isnull=False).count(),
                    "last_state": last_state.split(":")[-1] if last_state else None,
                }
            )
        return {"days": days, "total": profiles.count(), "users": users}

    @sync_to_async
    def update_user_email(self, user_id: int, email: str) -> bool:
        """Обновление email пользователя"""
        try:
            profile = TelegramProfile.objects.get(telegram_id=user_id)
            profile.email = email
            profile.save(update_fields=["email", "updated_at"])
            logger.info(f"Updated email for user {user_id}: {email}")
            return True
        except TelegramProfile.DoesNotExist:
            logger.error(f"User {user_id} not found for email update")
            return False
        except Exception as e:
            logger.error(f"Error updating email for user {user_id}: {e}")
            return False

    @sync_to_async
    def create_payment_order(
        self,
        user_id: int,
        plan_code: str,
        username: Optional[str] = None,
        email: Optional[str] = None,
    ) -> tuple[str, str]:
        """Создание заказа на оплату подписки

        Returns:
            tuple[order_id, payment_url]: ID заказа и ссылка на оплату
        """
        try:
            logger.info(
                f"[PAYMENT] Starting create_payment_order for user {user_id}, plan {plan_code}"
            )
            from asgiref.sync import async_to_sync
            from bot.services.prodamus_service import ProdamusService

            # Получаем тариф из БД
            try:
                logger.info(f"[PAYMENT] Looking for subscription plan: {plan_code}")
                subscription_plan = Subscription.objects.get(
                    code=plan_code, is_active=True
                )
                logger.info(
                    f"[PAYMENT] Found subscription: {subscription_plan.name}, price: {subscription_plan.price}"
                )
            except Subscription.DoesNotExist:
                logger.error(
                    f"[PAYMENT] Subscription plan '{plan_code}' not found or inactive"
                )
                raise ValueError(f"Тариф '{plan_code}' не найден")

            # Получаем профиль пользователя
            try:
                logger.info(f"[PAYMENT] Looking for user profile: {user_id}")
                profile = TelegramProfile.objects.get(telegram_id=user_id)
                logger.info(f"[PAYMENT] Found profile: {profile}")
            except TelegramProfile.DoesNotExist:
                logger.error(f"[PAYMENT] User {user_id} not found")
                raise ValueError(f"Пользователь не найден")

            # Получаем email из профиля, если не передан
            if not email and profile.email:
                email = profile.email
                logger.info(f"[PAYMENT] Using email from profile: {email}")

            # Создаем сервис Prodamus
            logger.info(f"[PAYMENT] Creating Prodamus service")
            prodamus = ProdamusService()

            # Генерируем order_id
            logger.info(f"[PAYMENT] Generating order_id")
            order_id = prodamus.generate_order_id(user_id, plan_code)
            logger.info(f"[PAYMENT] Generated order_id: {order_id}")

            # Создаем Payment запись
            logger.info(f"[PAYMENT] Creating Payment record in DB")
            payment = Payment.objects.create(
                telegram_profile=profile,
                subscription_plan=subscription_plan,
                order_id=order_id,
                amount=subscription_plan.price,
                status="pending",
                customer_email=email,
            )
            logger.info(f"[PAYMENT] Payment record created: {payment}")

            # Генерируем платежную ссылку (вызываем async метод синхронно)
            logger.info(f"[PAYMENT] Generating payment URL")
            payment_url = async_to_sync(prodamus.create_payment_link)(
                order_id=order_id,
                subscription_plan=subscription_plan,
                user_id=user_id,
                username=username,
                email=email,
            )
            logger.info(f"[PAYMENT] Payment URL generated: {payment_url[:100]}...")

            logger.info(
                f"[PAYMENT] SUCCESS: Created payment order {order_id} for user {user_id}: "
                f"{subscription_plan.name} ({subscription_plan.price}₽)"
            )

            return order_id, payment_url

        except Exception as e:
            logger.error(f"[PAYMENT] ERROR creating payment order: {e}", exc_info=True)
            raise

    @sync_to_async
    def can_start_session(self, user_id: int) -> bool:
        """Проверка возможности начать новую сессию"""
        try:
            profile = TelegramProfile.objects.select_related(
                "current_subscription"
            ).get(telegram_id=user_id)
            return profile.can_start_session()
        except TelegramProfile.DoesNotExist:
            logger.warning(f"User {user_id} not found for session check")
            return False
        except Exception as e:
            logger.error(f"Error checking session limit: {e}")
            return False

    @sync_to_async
    def create_session(
        self,
        user_id: int,
        request_text: str,
        request_type: str,
        card_type: str,
        card_number: int,
    ) -> None:
        """Создание новой сессии пользователя"""
        try:
            profile = TelegramProfile.objects.get(telegram_id=user_id)

            UserSession.objects.create(
                telegram_profile=profile,
                request_text=request_text,
                request_type=request_type,
                card_type=card_type,
                card_number=card_number,
                started_at=timezone.now(),
            )

            logger.info(
                f"Created session for user {user_id}: {request_type}, "
                f"card {card_type} #{card_number}"
            )

        except TelegramProfile.DoesNotExist:
            logger.error(f"User {user_id} not found for creating session")
        except Exception as e:
            logger.error(f"Error creating session: {e}")
            raise

    @sync_to_async
    def complete_latest_session(self, user_id: int) -> None:
        """Завершение последней незавершенной сессии пользователя"""
        try:
            profile = TelegramProfile.objects.get(telegram_id=user_id)

            # Находим последнюю незавершенную сессию
            session = (
                UserSession.objects.filter(
                    telegram_profile=profile, completed_at__isnull=True
                )
                .order_by("-started_at")
                .first()
            )

            if session:
                session.completed_at = timezone.now()
                session.save()
                logger.info(f"Completed session {session.id} for user {user_id}")
            else:
                logger.warning(f"No active session found for user {user_id}")

        except TelegramProfile.DoesNotExist:
            logger.error(f"User {user_id} not found for completing session")
        except Exception as e:
            logger.error(f"Error completing session: {e}")
            raise

    @sync_to_async
    def get_user_cards_limit(self, user_id: int) -> Optional[int]:
        """Получение лимита доступных карт для пользователя

        Returns:
            int: лимит для free (10)
            None: без ограничений для premium
        """
        profile = TelegramProfile.objects.select_related("current_subscription").get(
            telegram_id=user_id
        )
        return profile.get_available_card_count()
