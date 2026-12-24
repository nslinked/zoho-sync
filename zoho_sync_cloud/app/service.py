import hashlib
import json
import logging
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .config import Settings
from .errors import (
    AppError,
    DuplicatePaymentError,
    NoOpenInvoicesError,
    NotFoundError,
    PreviewInvalidError,
    RemainderError,
    StalePreviewError,
    ValidationAppError,
    ZohoError,
    ZohoWriteError,
)
from .repository import PaymentRepository
from .schemas import (
    CustomerIdInput,
    CustomerPaymentsInput,
    GetItemPriceInput,
    InvoiceIdInput,
    PreviewPaymentInput,
    RecordPaymentInput,
)

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")
ZERO = Decimal("0.00")


def q2(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def dec(value) -> Decimal:
    if value is None or value == "":
        return ZERO
    return q2(value)


def money_json(value) -> float:
    return float(q2(value))


def optional_money_json(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(q2(value))
    except Exception:
        return None


def as_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def allocations_list(preview: dict[str, Any]) -> list[dict[str, Any]]:
    allocations = preview.get("allocations") or []
    if isinstance(allocations, str):
        allocations = json.loads(allocations)
    return list(allocations)


def normalize_invoice(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "invoice_id": str(raw.get("invoice_id") or ""),
        "invoice_number": raw.get("invoice_number"),
        "date": str(raw.get("date") or "")[:10],
        "due_date": str(raw.get("due_date") or "")[:10] or None,
        "status": raw.get("status"),
        "customer_id": str(raw.get("customer_id") or ""),
        "customer_name": raw.get("customer_name"),
        "currency_code": raw.get("currency_code") or "INR",
        "total": dec(raw.get("total")),
        "balance": dec(raw.get("balance")),
    }


def invoice_json(invoice: dict[str, Any]) -> dict[str, Any]:
    data = dict(invoice)
    data["total"] = money_json(invoice["total"])
    data["balance"] = money_json(invoice["balance"])
    return data


def is_open_invoice(invoice: dict[str, Any]) -> bool:
    status = str(invoice.get("status") or "").strip().lower()
    if status in ("draft", "void"):
        return False
    return invoice["balance"] > ZERO


def normalize_payment(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "payment_id": str(raw.get("payment_id") or ""),
        "payment_number": raw.get("payment_number"),
        "date": str(raw.get("date") or "")[:10],
        "amount": dec(raw.get("amount")),
        "reference_number": raw.get("reference_number"),
        "customer_id": str(raw.get("customer_id") or ""),
        "customer_name": raw.get("customer_name"),
        "invoices": [
            {
                "invoice_id": str(item.get("invoice_id") or ""),
                "invoice_number": item.get("invoice_number"),
                "amount_applied": money_json(dec(item.get("amount_applied"))),
            }
            for item in (raw.get("invoices") or [])
        ],
    }


def payment_json(payment: dict[str, Any]) -> dict[str, Any]:
    data = dict(payment)
    data["amount"] = money_json(payment["amount"])
    return data


def find_duplicate_payment(
    payments: list[dict[str, Any]],
    payment_date: str,
    amount: Decimal,
    bank_ref: str,
) -> str | None:
    ref_norm = bank_ref.strip().lower()
    for payment in payments:
        payment_ref = str(payment.get("reference_number") or "").strip().lower()
        same_ref = bool(ref_norm) and payment_ref == ref_norm
        payment_amount = dec(payment.get("amount"))
        same_money = (
            str(payment.get("date") or "")[:10] == payment_date
            and abs(payment_amount - q2(amount)) < CENT
        )
        if same_ref or same_money:
            return str(payment.get("payment_id") or "unknown")
    return None


def allocate(
    amount: Decimal, open_invoices: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], Decimal]:
    remaining = q2(amount)
    allocations: list[dict[str, Any]] = []
    for invoice in sorted(
        open_invoices,
        key=lambda inv: (
            inv.get("date") or "",
            inv.get("invoice_number") or "",
            inv.get("invoice_id") or "",
        ),
    ):
        if remaining <= ZERO:
            break
        balance = dec(invoice.get("balance"))
        if balance <= ZERO:
            continue
        applied = min(remaining, balance)
        allocations.append(
            {
                "invoice_id": invoice["invoice_id"],
                "invoice_number": invoice.get("invoice_number"),
                "invoice_date": invoice.get("date"),
                "balance_at_preview": balance,
                "amount_applied": q2(applied),
            }
        )
        remaining = q2(remaining - applied)
    return allocations, remaining


def extract_pricebook_rate(data: dict[str, Any], item_id: str) -> Decimal | None:
    if not isinstance(data, dict):
        return None
    for key in ("pricebook_rate", "rate"):
        if isinstance(data.get(key), (int, float, str)):
            try:
                return dec(data[key])
            except Exception:
                pass
    for list_key in (
        "pricebook_rates",
        "pricebook_items",
        "items",
        "pricelists",
        "pricebooks",
    ):
        for entry in data.get(list_key) or []:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("item_id")) == str(item_id):
                for key in ("pricebook_rate", "rate"):
                    if entry.get(key) is not None:
                        return dec(entry[key])
            for nested_key in ("pricebook_items",):
                for nested in entry.get(nested_key) or []:
                    if (
                        isinstance(nested, dict)
                        and str(nested.get("item_id")) == str(item_id)
                        and nested.get("pricebook_rate") is not None
                    ):
                        return dec(nested["pricebook_rate"])
    return None


def extract_payment_object(response: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(response, dict):
        return {}
    for key in ("payment", "customerpayment", "customer_payment"):
        value = response.get(key)
        if isinstance(value, dict):
            return value
    if response.get("payment_id"):
        return response
    return {}


class PaymentService:
    def __init__(
        self,
        repository: PaymentRepository,
        zoho,
        settings: Settings,
    ):
        self.repository = repository
        self.zoho = zoho
        self.settings = settings

    @property
    def preview_ttl_seconds(self) -> int:
        return int(self.settings.preview_ttl_minutes * 60)

    async def get_item_price(self, raw_input: GetItemPriceInput) -> dict[str, Any]:
        item = await self.zoho.get_item(raw_input.item_id)
        pricebook_rate = None
        if raw_input.pricebook_id:
            data = await self.zoho.get_pricebook_rate(
                raw_input.item_id, raw_input.pricebook_id
            )
            pricebook_rate = extract_pricebook_rate(data, raw_input.item_id)
            if pricebook_rate is None:
                raise NotFoundError(
                    f"No pricebook rate found for item {raw_input.item_id} "
                    f"in pricebook {raw_input.pricebook_id}."
                )
        return {
            "item_id": str(item.get("item_id") or raw_input.item_id),
            "name": item.get("name"),
            "sku": item.get("sku"),
            "unit": item.get("unit"),
            "currency_code": item.get("currency_code") or "INR",
            "rate": optional_money_json(item.get("rate")),
            "sales_rate": optional_money_json(item.get("sales_rate")),
            "purchase_rate": optional_money_json(item.get("purchase_rate")),
            "tax_name": item.get("tax_name"),
            "tax_percentage": item.get("tax_percentage"),
            "stock_on_hand": item.get("stock_on_hand"),
            "pricebook_id": raw_input.pricebook_id,
            "pricebook_rate": (
                money_json(pricebook_rate) if pricebook_rate is not None else None
            ),
        }

    async def get_invoice_details(self, raw_input: InvoiceIdInput) -> dict[str, Any]:
        raw_invoice = await self.zoho.get_invoice(raw_input.invoice_id)
        invoice = normalize_invoice(raw_invoice)
        result = invoice_json(invoice)
        result["line_items"] = [
            {
                "item_id": li.get("item_id"),
                "name": li.get("name"),
                "description": li.get("description"),
                "quantity": li.get("quantity"),
                "unit": li.get("unit"),
                "rate": optional_money_json(li.get("rate")),
                "item_total": optional_money_json(li.get("item_total")),
            }
            for li in (raw_invoice.get("line_items") or [])
        ]
        return result

    async def list_open_invoices(self, raw_input: CustomerIdInput) -> dict[str, Any]:
        raw_invoices = await self.zoho.list_invoices(raw_input.customer_id)
        open_invoices = [
            normalize_invoice(inv)
            for inv in raw_invoices
            if is_open_invoice(normalize_invoice(inv))
        ]
        open_invoices.sort(
            key=lambda inv: (
                inv.get("date") or "",
                inv.get("invoice_number") or "",
                inv.get("invoice_id") or "",
            )
        )
        return {
            "customer_id": raw_input.customer_id,
            "count": len(open_invoices),
            "invoices": [invoice_json(inv) for inv in open_invoices],
        }

    async def get_customer_payments(
        self, raw_input: CustomerPaymentsInput
    ) -> dict[str, Any]:
        raw_payments = await self.zoho.list_customer_payments(raw_input.customer_id)
        payments = [normalize_payment(p) for p in raw_payments]
        filtered = []
        for payment in payments:
            payment_date = payment.get("date") or ""
            if raw_input.from_date and payment_date < raw_input.from_date.isoformat():
                continue
            if raw_input.to_date and payment_date > raw_input.to_date.isoformat():
                continue
            filtered.append(payment)
        filtered.sort(
            key=lambda p: (p.get("date") or "", p.get("payment_id") or ""),
            reverse=True,
        )
        return {
            "customer_id": raw_input.customer_id,
            "from_date": raw_input.from_date.isoformat() if raw_input.from_date else None,
            "to_date": raw_input.to_date.isoformat() if raw_input.to_date else None,
            "count": len(filtered),
            "payments": [payment_json(p) for p in filtered],
        }

    async def preview_payment(self, raw_input: PreviewPaymentInput) -> dict[str, Any]:
        customer_id = raw_input.customer_id
        bank_ref = raw_input.bank_ref
        amount = q2(raw_input.amount)
        payment_date = raw_input.payment_date

        raw_invoices = await self.zoho.list_invoices(customer_id)
        open_invoices = [
            normalize_invoice(inv)
            for inv in raw_invoices
            if is_open_invoice(normalize_invoice(inv))
        ]

        raw_payments = await self.zoho.list_customer_payments(customer_id)
        existing_payments = [normalize_payment(p) for p in raw_payments]
        duplicate_id = find_duplicate_payment(
            existing_payments, payment_date.isoformat(), amount, bank_ref
        )
        if duplicate_id:
            raise DuplicatePaymentError(
                "Duplicate check failed: customer payment %s already has the same "
                "reference or the same date and amount." % duplicate_id
            )

        eligible = [
            inv
            for inv in open_invoices
            if (inv.get("date") or "")[:10] <= payment_date.isoformat()
        ]
        allocations, remainder = allocate(amount, eligible)
        if not allocations:
            raise NoOpenInvoicesError(
                "No open invoices dated on or before %s can receive this payment."
                % payment_date.isoformat()
            )
        if remainder > ZERO and not raw_input.allow_remainder:
            raise RemainderError(
                "Amount is larger than all open invoices. Unapplied remainder is "
                "₹%s. Set allow_remainder=true to record it with the remainder."
                % "{:,.2f}".format(remainder)
            )

        customer_name = None
        for invoice in open_invoices:
            if invoice.get("customer_name"):
                customer_name = invoice["customer_name"]
                break

        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=self.preview_ttl_seconds)
        preview_db_id = uuid.uuid4()
        raw_token = "prev_" + secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        applied_total = q2(sum((a["amount_applied"] for a in allocations), ZERO))

        stored_allocations = [
            {
                "invoice_id": app["invoice_id"],
                "invoice_number": app.get("invoice_number"),
                "invoice_date": app.get("invoice_date"),
                "balance_at_preview": str(q2(app["balance_at_preview"])),
                "amount_applied": str(q2(app["amount_applied"])),
            }
            for app in allocations
        ]

        record = {
            "id": preview_db_id,
            "token_hash": token_hash,
            "customer_id": customer_id,
            "customer_name": customer_name,
            "amount": amount,
            "payment_date": payment_date,
            "bank_ref": bank_ref,
            "allow_remainder": raw_input.allow_remainder,
            "status": "pending",
            "allocations": stored_allocations,
            "applied_total": applied_total,
            "unapplied_remainder": q2(remainder),
            "idempotency_key": "preview:" + str(preview_db_id),
            "expires_at": expires_at,
        }
        await self.repository.create_preview(record)

        return {
            "status": "preview",
            "preview_id": raw_token,
            "expires_at": expires_at.isoformat(),
            "expires_in_seconds": self.preview_ttl_seconds,
            "customer_id": customer_id,
            "customer_name": customer_name,
            "amount": money_json(amount),
            "payment_date": payment_date.isoformat(),
            "bank_ref": bank_ref,
            "payment_mode": self.settings.zoho_payment_mode,
            "invoices": [
                {
                    "invoice_id": app["invoice_id"],
                    "invoice_number": app.get("invoice_number"),
                    "invoice_date": app.get("invoice_date"),
                    "balance_at_preview": money_json(app["balance_at_preview"]),
                    "amount_applied": money_json(app["amount_applied"]),
                }
                for app in allocations
            ],
            "applied_total": money_json(applied_total),
            "unapplied_remainder": money_json(remainder),
            "next_step": (
                "Show this preview to the user. Only after explicit confirmation, "
                "call record_payment with this preview_id."
            ),
        }

    def _status_error(self, preview: dict[str, Any]) -> AppError:
        status = preview.get("status")
        if status == "recorded":
            from .errors import PreviewAlreadyUsedError

            return PreviewAlreadyUsedError(
                "Preview was already used. Create a new preview."
            )
        if status == "executing":
            from .errors import PreviewInUseError

            return PreviewInUseError(
                "Preview is already being recorded. Check the result before retrying."
            )
        if status == "expired":
            from .errors import PreviewExpiredError

            return PreviewExpiredError("Preview has expired. Create a new preview.")
        if status == "failed":
            from .errors import PreviewFailedError

            return PreviewFailedError("Preview failed earlier. Create a new preview.")
        return PreviewInvalidError("Preview is not pending.")

    async def record_payment(self, raw_input: RecordPaymentInput) -> dict[str, Any]:
        token = raw_input.preview_id
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        preview = await self.repository.get_preview_by_token_hash(token_hash)
        if preview is None:
            from .errors import PreviewNotFoundError

            raise PreviewNotFoundError("Preview not found. Create a new preview first.")
        if preview.get("status") == "pending" and preview["expires_at"] <= datetime.now(
            timezone.utc
        ):
            from .errors import PreviewExpiredError

            raise PreviewExpiredError("Preview has expired. Create a new preview first.")
        if preview.get("status") != "pending":
            raise self._status_error(preview)

        customer_id = str(preview["customer_id"])
        bank_ref = str(preview["bank_ref"])
        amount = q2(preview["amount"])
        payment_date = as_date(preview["payment_date"])
        stored_allocations = allocations_list(preview)
        stored_remainder = q2(preview["unapplied_remainder"])
        allow_remainder = bool(preview["allow_remainder"])

        # Re-check live Zoho state before claiming the preview.
        raw_invoices = await self.zoho.list_invoices(customer_id)
        current_open = [
            normalize_invoice(inv)
            for inv in raw_invoices
            if is_open_invoice(normalize_invoice(inv))
        ]
        eligible = [
            inv
            for inv in current_open
            if (inv.get("date") or "")[:10] <= payment_date.isoformat()
        ]
        current_allocations, current_remainder = allocate(amount, eligible)
        if current_remainder > ZERO and not allow_remainder:
            raise StalePreviewError(
                "Zoho invoice balances changed since the preview. Create a new preview."
            )
        old_pairs = [
            (str(app["invoice_id"]), q2(app["amount_applied"]))
            for app in stored_allocations
        ]
        new_pairs = [
            (app["invoice_id"], q2(app["amount_applied"])) for app in current_allocations
        ]
        if old_pairs != new_pairs or stored_remainder != current_remainder:
            raise StalePreviewError(
                "Zoho invoice balances changed since the preview. Create a new preview."
            )

        raw_payments = await self.zoho.list_customer_payments(customer_id)
        current_payments = [normalize_payment(p) for p in raw_payments]
        duplicate_id = find_duplicate_payment(
            current_payments, payment_date.isoformat(), amount, bank_ref
        )
        if duplicate_id:
            raise DuplicatePaymentError(
                "Duplicate check failed: customer payment %s already has the same "
                "reference or the same date and amount." % duplicate_id
            )

        claimed = await self.repository.claim_preview_for_recording(token_hash)
        preview_db_id = claimed["id"]
        record_id = claimed["record_id"]
        claimed_allocations = allocations_list(claimed)

        payload: dict[str, Any] = {
            "customer_id": customer_id,
            "payment_mode": self.settings.zoho_payment_mode,
            "amount": money_json(amount),
            "date": payment_date.isoformat(),
            "reference_number": bank_ref,
            "description": (
                "Customer payment recorded via MCP for bank reference %s" % bank_ref
            ),
            "invoices": [
                {
                    "invoice_id": str(app["invoice_id"]),
                    "amount_applied": money_json(app["amount_applied"]),
                }
                for app in claimed_allocations
            ],
        }
        if self.settings.zoho_default_deposit_account_id:
            payload["account_id"] = self.settings.zoho_default_deposit_account_id

        recovered = False
        try:
            response = await self.zoho.create_customer_payment(payload)
        except ZohoError as exc:
            if exc.ambiguous:
                recovered_payment = await self._find_matching_payment_raw(
                    customer_id, payment_date.isoformat(), amount, bank_ref
                )
                if recovered_payment:
                    logger.warning(
                        "Recovered ambiguous Zoho payment write for preview %s via lookup.",
                        preview_db_id,
                    )
                    zoho_payment_id = str(
                        recovered_payment.get("payment_id") or ""
                    ) or None
                    zoho_payment_number = recovered_payment.get("payment_number")
                    await self.repository.finalize_recording(
                        preview_db_id,
                        record_id,
                        zoho_payment_id,
                        zoho_payment_number,
                        {"recovered": True, "payment": recovered_payment},
                    )
                    return self._record_response(
                        claimed,
                        zoho_payment_id,
                        zoho_payment_number,
                        recovered=True,
                    )
            await self.repository.fail_recording(preview_db_id, record_id, str(exc))
            raise ZohoWriteError(
                "Zoho did not accept the payment. No local success was recorded. "
                "Reason: %s" % exc
            ) from exc

        payment_obj = extract_payment_object(response)
        zoho_payment_id = str(payment_obj.get("payment_id") or "") or None
        zoho_payment_number = payment_obj.get("payment_number")
        if not zoho_payment_id:
            recovered_payment = await self._find_matching_payment_raw(
                customer_id, payment_date.isoformat(), amount, bank_ref
            )
            if recovered_payment:
                zoho_payment_id = str(
                    recovered_payment.get("payment_id") or ""
                ) or None
                zoho_payment_number = (
                    recovered_payment.get("payment_number") or zoho_payment_number
                )

        await self.repository.finalize_recording(
            preview_db_id,
            record_id,
            zoho_payment_id,
            zoho_payment_number,
            response if isinstance(response, dict) else {},
        )
        return self._record_response(
            claimed, zoho_payment_id, zoho_payment_number, recovered=recovered
        )

    async def _find_matching_payment_raw(
        self,
        customer_id: str,
        payment_date: str,
        amount: Decimal,
        bank_ref: str,
    ) -> dict[str, Any] | None:
        try:
            raw_payments = await self.zoho.list_customer_payments(customer_id)
        except Exception:
            return None
        normalized = [normalize_payment(p) for p in raw_payments]
        duplicate_id = find_duplicate_payment(normalized, payment_date, amount, bank_ref)
        if not duplicate_id or duplicate_id == "unknown":
            return None
        for raw in raw_payments:
            if str(raw.get("payment_id") or "") == duplicate_id:
                return raw
        return None

    def _record_response(
        self,
        preview: dict[str, Any],
        zoho_payment_id: str | None,
        zoho_payment_number: str | None,
        *,
        recovered: bool = False,
    ) -> dict[str, Any]:
        allocations = allocations_list(preview)
        payment_date = as_date(preview["payment_date"])
        return {
            "status": "recorded",
            "recorded": True,
            "zoho_payment_id": zoho_payment_id,
            "zoho_payment_number": zoho_payment_number,
            "customer_id": str(preview["customer_id"]),
            "customer_name": preview.get("customer_name"),
            "amount": money_json(preview["amount"]),
            "payment_date": payment_date.isoformat(),
            "bank_ref": str(preview["bank_ref"]),
            "invoices": [
                {
                    "invoice_id": str(app["invoice_id"]),
                    "invoice_number": app.get("invoice_number"),
                    "invoice_date": app.get("invoice_date"),
                    "amount_applied": money_json(app["amount_applied"]),
                }
                for app in allocations
            ],
            "applied_total": money_json(preview["applied_total"]),
            "unapplied_remainder": money_json(preview["unapplied_remainder"]),
            "recovered_from_zoho_lookup": recovered,
        }
