import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

import asyncpg
from asyncpg.exceptions import UniqueViolationError

from .errors import (
    DuplicatePaymentError,
    DuplicatePreviewError,
    PreviewAlreadyUsedError,
    PreviewExpiredError,
    PreviewFailedError,
    PreviewInvalidError,
    PreviewInUseError,
    PreviewNotFoundError,
)

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "migrations" / "001_init.sql"


class PaymentRepository(Protocol):
    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def ping(self) -> None: ...
    async def create_preview(self, record: dict[str, Any]) -> None: ...
    async def get_preview_by_token_hash(self, token_hash: str) -> dict[str, Any] | None: ...
    async def claim_preview_for_recording(self, token_hash: str) -> dict[str, Any]: ...
    async def finalize_recording(
        self,
        preview_id,
        record_id,
        zoho_payment_id: str | None,
        zoho_payment_number: str | None,
        response: dict[str, Any] | None,
    ) -> None: ...
    async def fail_recording(self, preview_id, record_id, reason: str) -> None: ...
    async def log_audit(self, entry: dict[str, Any]) -> None: ...


def _as_json(value):
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _as_dict(row) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class PostgresRepository:
    """Postgres persistence for previews, idempotency records, and audit logs."""

    def __init__(self, database_url: str, *, min_size: int = 1, max_size: int = 10):
        self.database_url = database_url
        self.min_size = min_size
        self.max_size = max_size
        self.pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        if self.pool is not None:
            return

        async def init_connection(con):
            await con.set_type_codec(
                "jsonb",
                encoder=_as_json,
                decoder=json.loads,
                schema="pg_catalog",
            )
            await con.set_type_codec(
                "json",
                encoder=_as_json,
                decoder=json.loads,
                schema="pg_catalog",
            )

        self.pool = await asyncpg.create_pool(
            self.database_url,
            min_size=self.min_size,
            max_size=self.max_size,
            init=init_connection,
        )
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        async with self.pool.acquire() as con:
            await con.execute(schema_sql)

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

    def _pool(self) -> asyncpg.Pool:
        if self.pool is None:
            raise RuntimeError("Database pool is not connected.")
        return self.pool

    async def ping(self) -> None:
        async with self._pool().acquire() as con:
            await con.fetchval("SELECT 1")

    async def create_preview(self, record: dict[str, Any]) -> None:
        pool = self._pool()
        async with pool.acquire() as con:
            async with con.transaction():
                await con.execute(
                    "UPDATE payment_previews SET status='expired' "
                    "WHERE status='pending' AND expires_at <= now()"
                )
                existing = await con.fetchrow(
                    "SELECT id, expires_at FROM payment_previews "
                    "WHERE customer_id=$1 AND lower(bank_ref)=lower($2) "
                    "AND status IN ('pending', 'executing', 'recorded')",
                    record["customer_id"],
                    record["bank_ref"],
                )
                if existing:
                    raise DuplicatePreviewError(
                        "An active preview already exists for this customer and bank reference. "
                        "Use that preview or wait for it to expire."
                    )
                existing_payment = await con.fetchrow(
                    "SELECT id FROM recorded_payments "
                    "WHERE lower(bank_ref)=lower($1) "
                    "AND status IN ('pending', 'recorded')",
                    record["bank_ref"],
                )
                if existing_payment:
                    raise DuplicatePaymentError(
                        "A payment with bank reference '%s' is already recorded or being recorded."
                        % record["bank_ref"]
                    )
                try:
                    await con.execute(
                        """
                        INSERT INTO payment_previews (
                            id, token_hash, customer_id, customer_name,
                            amount, payment_date, bank_ref, allow_remainder,
                            status, allocations, applied_total, unapplied_remainder,
                            idempotency_key, expires_at
                        ) VALUES (
                            $1, $2, $3, $4,
                            $5, $6, $7, $8,
                            'pending', $9, $10, $11,
                            $12, $13
                        )
                        """,
                        record["id"],
                        record["token_hash"],
                        record["customer_id"],
                        record.get("customer_name"),
                        record["amount"],
                        record["payment_date"],
                        record["bank_ref"],
                        record["allow_remainder"],
                        record["allocations"],
                        record["applied_total"],
                        record["unapplied_remainder"],
                        record["idempotency_key"],
                        record["expires_at"],
                    )
                except UniqueViolationError as exc:
                    raise DuplicatePreviewError(
                        "An active preview already exists for this customer and bank reference."
                    ) from exc

    async def get_preview_by_token_hash(
        self, token_hash: str
    ) -> dict[str, Any] | None:
        pool = self._pool()
        async with pool.acquire() as con:
            row = await con.fetchrow(
                "SELECT * FROM payment_previews WHERE token_hash=$1", token_hash
            )
            if row is None:
                return None
            data = dict(row)
            if data["status"] == "pending" and data["expires_at"] <= datetime.now(
                timezone.utc
            ):
                await con.execute(
                    "UPDATE payment_previews SET status='expired' "
                    "WHERE id=$1 AND status='pending'",
                    data["id"],
                )
                data["status"] = "expired"
            return data

    async def claim_preview_for_recording(self, token_hash: str) -> dict[str, Any]:
        pool = self._pool()
        async with pool.acquire() as con:
            async with con.transaction():
                row = await con.fetchrow(
                    "SELECT * FROM payment_previews WHERE token_hash=$1 FOR UPDATE",
                    token_hash,
                )
                if row is None:
                    raise PreviewNotFoundError(
                        "Preview not found. Create a new preview first."
                    )
                data = dict(row)
                if data["status"] == "pending" and data["expires_at"] <= datetime.now(
                    timezone.utc
                ):
                    await con.execute(
                        "UPDATE payment_previews SET status='expired' WHERE id=$1",
                        data["id"],
                    )
                    raise PreviewExpiredError(
                        "Preview has expired. Create a new preview first."
                    )

                status = data["status"]
                if status == "recorded":
                    raise PreviewAlreadyUsedError(
                        "Preview was already used. Create a new preview."
                    )
                if status == "executing":
                    raise PreviewInUseError(
                        "Preview is already being recorded. Check the result before retrying."
                    )
                if status == "expired":
                    raise PreviewExpiredError(
                        "Preview has expired. Create a new preview first."
                    )
                if status == "failed":
                    raise PreviewFailedError(
                        "Preview failed earlier. Create a new preview."
                    )
                if status != "pending":
                    raise PreviewInvalidError("Preview is not pending.")

                active = await con.fetchrow(
                    "SELECT id FROM recorded_payments "
                    "WHERE lower(bank_ref)=lower($1) "
                    "AND status IN ('pending', 'recorded')",
                    data["bank_ref"],
                )
                if active:
                    raise DuplicatePaymentError(
                        "A payment with bank reference '%s' is already recorded or being recorded."
                        % data["bank_ref"]
                    )

                record_id = uuid.uuid4()
                idempotency_key = "record:" + str(data["id"])
                try:
                    await con.execute(
                        "UPDATE payment_previews SET status='executing', used_at=now() "
                        "WHERE id=$1",
                        data["id"],
                    )
                    await con.execute(
                        """
                        INSERT INTO recorded_payments (
                            id, preview_id, idempotency_key,
                            customer_id, customer_name, bank_ref,
                            amount, payment_date, status
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'pending')
                        """,
                        record_id,
                        data["id"],
                        idempotency_key,
                        data["customer_id"],
                        data.get("customer_name"),
                        data["bank_ref"],
                        data["amount"],
                        data["payment_date"],
                    )
                except UniqueViolationError as exc:
                    raise DuplicatePaymentError(
                        "A payment with bank reference '%s' is already recorded or being recorded."
                        % data["bank_ref"]
                    ) from exc

                data["status"] = "executing"
                data["record_id"] = record_id
                data["record_idempotency_key"] = idempotency_key
                return data

    async def finalize_recording(
        self,
        preview_id,
        record_id,
        zoho_payment_id: str | None,
        zoho_payment_number: str | None,
        response: dict[str, Any] | None,
    ) -> None:
        pool = self._pool()
        async with pool.acquire() as con:
            async with con.transaction():
                await con.execute(
                    """
                    UPDATE payment_previews
                    SET status='recorded',
                        zoho_payment_id=$2,
                        zoho_response=$3,
                        used_at=COALESCE(used_at, now())
                    WHERE id=$1
                    """,
                    preview_id,
                    zoho_payment_id,
                    response or {},
                )
                await con.execute(
                    """
                    UPDATE recorded_payments
                    SET status='recorded',
                        recorded_at=now(),
                        zoho_payment_id=$2,
                        zoho_payment_number=$3,
                        response=$4
                    WHERE id=$1
                    """,
                    record_id,
                    zoho_payment_id,
                    zoho_payment_number,
                    response or {},
                )

    async def fail_recording(self, preview_id, record_id, reason: str) -> None:
        pool = self._pool()
        async with pool.acquire() as con:
            async with con.transaction():
                await con.execute(
                    """
                    UPDATE payment_previews
                    SET status='failed',
                        failed_at=now(),
                        failure_reason=$2,
                        used_at=COALESCE(used_at, now())
                    WHERE id=$1
                    """,
                    preview_id,
                    reason[:2000],
                )
                await con.execute(
                    """
                    UPDATE recorded_payments
                    SET status='failed',
                        failure_reason=$2,
                        response=$3
                    WHERE id=$1
                    """,
                    record_id,
                    reason[:2000],
                    {"error": reason[:2000]},
                )

    async def log_audit(self, entry: dict[str, Any]) -> None:
        pool = self._pool()
        async with pool.acquire() as con:
            await con.execute(
                """
                INSERT INTO audit_logs (
                    request_id, actor, tool, action, resource_id,
                    request_payload, response_payload, outcome,
                    error_code, duration_ms
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                """,
                entry["request_id"],
                entry.get("actor"),
                entry["tool"],
                entry.get("action") or "call",
                entry.get("resource_id"),
                entry.get("request_payload") or {},
                entry.get("response_payload"),
                entry["outcome"],
                entry.get("error_code"),
                entry.get("duration_ms"),
            )
