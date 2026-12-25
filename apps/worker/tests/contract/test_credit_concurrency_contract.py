"""Concurrent credit changes for one user must behave as if they ran in turn."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from time import monotonic, sleep
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from support.contract_database import insert_contract_user

_EXPIRED_GRANT: int = 10_000_000
_VALID_GRANT: int = 5_000_000
_CHARGE: int = 1_000_000


def _insert_balance(engine: Engine, *, user_id: str, expired: int, valid: int) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with engine.begin() as connection:
        insert_contract_user(connection, user_id=user_id)
        connection.execute(
            text(
                "INSERT INTO user_balances (user_id, credits_balance, user_tier, created_at, updated_at) "
                "VALUES (:user_id, :balance, 'free', :now, :now)"
            ),
            {"user_id": user_id, "balance": expired + valid, "now": now},
        )
        for amount, created_at in ((expired, now - timedelta(days=400)), (valid, now)):
            if amount == 0:
                continue
            parameters = {
                "id": str(uuid4()), "user_id": user_id, "amount": amount, "created_at": created_at,
            }
            connection.execute(
                text(
                    "INSERT INTO credits_transactions (id, user_id, credits_amount, transaction_type, created_at) "
                    "VALUES (:id, :user_id, :amount, 'purchase', :created_at)"
                ),
                parameters,
            )
            connection.execute(
                text(
                    "INSERT INTO payment_records (id, user_id, payment_type, amount_cents, currency, status, "
                    "credits_amount, created_at, updated_at) "
                    "VALUES (:id, :user_id, 'credits_package', 0, 'USD', 'succeeded', :amount, :created_at, :created_at)"
                ),
                parameters,
            )


def _wait_until_blocked(engine: Engine, backend_pid: int, charge: Future[int]) -> None:
    """Wait until the second charge waits for a lock held by the first one."""
    deadline = monotonic() + 30
    while monotonic() < deadline:
        with engine.connect() as connection:
            wait_type = connection.scalar(
                text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"), {"pid": backend_pid}
            )
        if wait_type == "Lock":
            return
        if charge.done():
            charge.result()
            raise AssertionError("The second charge did not wait for the first one")
        sleep(0.05)
    raise AssertionError("The second charge never waited for a lock")


def _charge_twice_at_once(engine: Engine, user_id: str) -> Future[int]:
    """Start a second charge while the first one is uncommitted, then commit the first."""
    from shared.core.database_sync import get_sync_session_factory
    from shared.services.billing.credits_sync_service import SyncCreditsService

    sessions = get_sync_session_factory()
    credits = SyncCreditsService()
    with ThreadPoolExecutor(max_workers=1) as executor, sessions() as first, sessions() as second:
        credits.deduct_credits(first, user_id, _CHARGE, "first charge")
        backend_pid = second.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(backend_pid, int)

        def charge_second() -> int:
            balance = credits.deduct_credits(second, user_id, _CHARGE, "second charge")
            second.commit()
            return balance

        charge = executor.submit(charge_second)
        try:
            _wait_until_blocked(engine, backend_pid, charge)
        finally:
            first.commit()
        charge.exception(timeout=30)
    return charge


def _read_balances(engine: Engine, user_id: str) -> tuple[int, int, int]:
    """Return the stored balance, the ledger total and the number of expirations."""
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT (SELECT credits_balance FROM user_balances WHERE user_id = :user_id), "
                "CAST(SUM(credits_amount) AS BIGINT), COUNT(*) FILTER (WHERE transaction_type = 'expiration') "
                "FROM credits_transactions WHERE user_id = :user_id"
            ),
            {"user_id": user_id},
        ).one()
    return row[0], row[1], row[2]


def test_concurrent_charges_expire_an_old_grant_once(worker_contract_environment: None) -> None:
    from shared.core.database_sync import get_sync_engine

    engine = get_sync_engine()
    user_id = f"credit-expiry-{uuid4().hex[:12]}"
    _insert_balance(engine, user_id=user_id, expired=_EXPIRED_GRANT, valid=_VALID_GRANT)

    charge = _charge_twice_at_once(engine, user_id)

    expected = _VALID_GRANT - 2 * _CHARGE
    assert _read_balances(engine, user_id) == (expected, expected, 1)
    assert charge.result() == expected


def test_concurrent_charges_cannot_overspend_the_balance(worker_contract_environment: None) -> None:
    from shared.core.database_sync import get_sync_engine
    from shared.core.exceptions.domain_exceptions import InsufficientCreditsException

    engine = get_sync_engine()
    user_id = f"credit-overspend-{uuid4().hex[:12]}"
    _insert_balance(engine, user_id=user_id, expired=0, valid=_CHARGE + _CHARGE // 2)

    charge = _charge_twice_at_once(engine, user_id)

    assert _read_balances(engine, user_id) == (_CHARGE // 2, _CHARGE // 2, 0)
    with pytest.raises(InsufficientCreditsException):
        charge.result()
