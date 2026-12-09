"""Фейковий поштовий клієнт: outbox, тимчасові збої, idempotency key, адреса не в логах."""

import logging

import pytest

from task_tracker_api.mail import FakeMailClient, TemporaryMailError

MAIL = {"to": "alice@example.com", "subject": "s", "body": "b"}


async def test_send_records_mail_in_outbox() -> None:
    client = FakeMailClient()

    await client.send(**MAIL, idempotency_key="k1")

    assert [(m.to, m.subject, m.idempotency_key) for m in client.outbox] == [
        ("alice@example.com", "s", "k1")
    ]


async def test_log_masks_the_address(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="task_tracker_api.mail")

    await FakeMailClient().send(**MAIL, idempotency_key="k1")

    assert "a***@example.com" in caplog.text
    assert "alice" not in caplog.text  # персональні дані не відкритим текстом


async def test_same_idempotency_key_sends_only_once(caplog: pytest.LogCaptureFixture) -> None:
    client = FakeMailClient()
    caplog.set_level(logging.INFO, logger="task_tracker_api.mail")

    await client.send(**MAIL, idempotency_key="k1")
    await client.send(**MAIL, idempotency_key="k1")

    assert len(client.outbox) == 1
    assert "дублікат проігноровано" in caplog.text


async def test_different_keys_send_separately() -> None:
    client = FakeMailClient()

    await client.send(**MAIL, idempotency_key="k1")
    await client.send(**MAIL, idempotency_key="k2")

    assert len(client.outbox) == 2


async def test_fails_first_n_attempts_then_succeeds(caplog: pytest.LogCaptureFixture) -> None:
    client = FakeMailClient(fail_first_attempts=2)
    caplog.set_level(logging.WARNING, logger="task_tracker_api.mail")

    for _ in range(2):
        with pytest.raises(TemporaryMailError):
            await client.send(**MAIL, idempotency_key="k1")
    assert client.outbox == []
    await client.send(**MAIL, idempotency_key="k1")  # третя спроба проходить

    assert len(client.outbox) == 1
    assert caplog.text.count("тимчасово недоступний") == 2


async def test_failure_counter_is_per_key() -> None:
    client = FakeMailClient(fail_first_attempts=1)

    with pytest.raises(TemporaryMailError):
        await client.send(**MAIL, idempotency_key="k1")
    with pytest.raises(TemporaryMailError):
        await client.send(**MAIL, idempotency_key="k2")  # у k2 своя перша спроба
    await client.send(**MAIL, idempotency_key="k1")
    await client.send(**MAIL, idempotency_key="k2")

    assert len(client.outbox) == 2


async def test_zero_failures_never_raises() -> None:
    client = FakeMailClient(fail_first_attempts=0)

    for i in range(5):
        await client.send(**MAIL, idempotency_key=f"k{i}")

    assert len(client.outbox) == 5
