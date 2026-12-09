"""Фейковий поштовий клієнт: замість справжнього SMTP/API пише в лог і в outbox.

Повторює дві властивості справжнього провайдера, на яких тримається ідемпотентність:
- idempotency_key: повторний виклик із тим самим ключем листа вдруге не надсилає (так працюють
  Stripe, SES, Postmark): це страхує вікно «надіслали, але впали до того, як записали в базу»;
- тимчасові помилки, які варто повторити (TemporaryMailError), на відміну від постійних.
"""

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


class TemporaryMailError(Exception):
    """Тимчасовий збій пошти (таймаут, 503 провайдера): повторити пізніше має сенс."""


@dataclass(frozen=True)
class SentMail:
    to: str
    subject: str
    body: str
    idempotency_key: str


def _mask(email: str) -> str:
    """a***@example.com: адреса в логах не відкритим текстом (це персональні дані)."""
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


class FakeMailClient:
    """fail_first_attempts: перші N спроб на кожен ключ кидають TemporaryMailError (для
    експериментів з ретраями). Лічильники й outbox живуть у пам'яті процесу."""

    def __init__(self, fail_first_attempts: int = 0) -> None:
        self._fail_first_attempts = fail_first_attempts
        self._attempts: dict[str, int] = {}
        self.outbox: list[SentMail] = []

    async def send(self, *, to: str, subject: str, body: str, idempotency_key: str) -> None:
        if any(mail.idempotency_key == idempotency_key for mail in self.outbox):
            logger.info("Лист із ключем %s уже надіслано, дублікат проігноровано", idempotency_key)
            return
        attempt = self._attempts[idempotency_key] = self._attempts.get(idempotency_key, 0) + 1
        if attempt <= self._fail_first_attempts:
            logger.warning(
                "Поштовий сервіс тимчасово недоступний (спроба %d, ключ %s)",
                attempt,
                idempotency_key,
            )
            raise TemporaryMailError(f"fake transient failure, attempt {attempt}")
        self.outbox.append(SentMail(to, subject, body, idempotency_key))
        logger.info("Лист надіслано: до %s, тема %r, ключ %s", _mask(to), subject, idempotency_key)
