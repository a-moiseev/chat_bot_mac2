"""Тесты для утилиты генерации и валидации токенов оплаты"""

from freezegun import freeze_time

from bot.services.payment_token import generate_payment_token, validate_payment_token


class TestGeneratePaymentToken:
    """Тесты генерации токенов"""

    def test_generate_token_different_for_different_users(self):
        """Токены для разных пользователей должны отличаться"""
        token1 = generate_payment_token(123456789, "user1")
        token2 = generate_payment_token(987654321, "user2")
        assert token1 != token2


class TestValidatePaymentToken:
    """Тесты валидации токенов"""

    def test_validate_valid_token(self):
        """Валидный токен должен декодироваться"""
        telegram_id = 123456789
        username = "test_user"

        token = generate_payment_token(telegram_id, username)
        data = validate_payment_token(token)

        assert data is not None
        assert data["telegram_id"] == telegram_id
        assert data["username"] == username

    def test_validate_token_without_username(self):
        """Токен без username должен декодироваться"""
        telegram_id = 123456789

        token = generate_payment_token(telegram_id)
        data = validate_payment_token(token)

        assert data is not None
        assert data["telegram_id"] == telegram_id
        assert data["username"] == ""

    def test_validate_expired_token(self):
        """Токен старше 24 часов не принимается"""
        with freeze_time("2026-01-01 12:00:00"):
            token = generate_payment_token(123456789, "test_user")
        with freeze_time("2026-01-02 12:00:01"):
            assert validate_payment_token(token) is None
        with freeze_time("2026-01-02 11:59:59"):
            assert validate_payment_token(token) is not None

    def test_validate_invalid_signature(self):
        """Невалидная подпись должна возвращать None"""
        data = validate_payment_token("invalid_token_12345")
        assert data is None

    def test_validate_tampered_token(self):
        """Измененный токен должен возвращать None"""
        token = generate_payment_token(123456789, "test_user")

        # Изменяем токен
        tampered_token = token[:-5] + "XXXXX"
        data = validate_payment_token(tampered_token)

        assert data is None

    def test_validate_empty_token(self):
        """Пустой токен должен возвращать None"""
        data = validate_payment_token("")
        assert data is None
