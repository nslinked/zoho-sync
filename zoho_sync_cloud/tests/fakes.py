import asyncio
import copy
import hashlib
import uuid
from datetime import datetime, timezone

from app.errors import (
    DuplicatePaymentError,
    DuplicatePreviewError,
    PreviewAlreadyUsedError,
    PreviewExpiredError,
    PreviewFailedError,
    PreviewNotFoundError,
    PreviewInUseError,
    ZohoError,
)


class FakeZoho:
    def __init__(self, *, invoices=None, payments=None, items=None):
        self.invoices = copy.deepcopy(invoices or [])
        self.payments = copy.deepcopy(payments or [])
        self.items = copy.deepcopy(items or [])
        self.pricebook_rates = {}
        self.created_payloads = []
        self.calls = []
        self.next_payment_id = 5000
        self.fail_after_create = None

    async def start(self):
        return self

    async def aclose(self):
        return None

    async def get_item(self, item_id):
        self.calls.append(("get_item", item_id))
        for item in self.items:
            if str(item.get("item_id")) == str(item_id):
                return copy.deepcopy(item)
        raise ZohoError(f"Item {item_id} was not found in Zoho Books.")

    async def get_pricebook_rate(self, item_id, pricebook_id, customer_id=None):
        self.calls.append(("get_pricebook_rate", item_id, pricebook_id))
        rate = self.pricebook_rates.get((str(pricebook_id), str(item_id)))
        if rate is None:
            return {"pricebook_rates": []}
        return {
            "pricebook_rates": [
                {"item_id": str(item_id), "pricebook_rate": rate}
            ]
        }

    async def get_invoice(self, invoice_id):
        self.calls.append(("get_invoice", invoice_id))
        for invoice in self.invoices:
            if str(invoice.get("invoice_id")) == str(invoice_id):
                return copy.deepcopy(invoice)
        raise ZohoError(f"Invoice {invoice_id} was not found in Zoho Books.")

    async def list_invoices(self, customer_id):
        self.calls.append(("list_invoices", customer_id))
        return [
            copy.deepcopy(invoice)
            for invoice in self.invoices
            if str(invoice.get("customer_id")) == str(customer_id)
        ]

    async def list_customer_payments(self, customer_id):
        self.calls.append(("list_customer_payments", customer_id))
        return [
            copy.deepcopy(payment)
            for payment in self.payments
            if str(payment.get("customer_id")) == str(customer_id)
        ]

    async def create_customer_payment(self, payload):
        self.calls.append(("create_customer_payment", copy.deepcopy(payload)))
        self.created_payloads.append(copy.deepcopy(payload))
        payment_id = str(self.next_payment_id)
        self.next_payment_id += 1
        payment = {
            "payment_id": payment_id,
            "payment_number": f"PAY-{payment_id}",
            "date": payload["date"],
            "amount": payload["amount"],
            "reference_number": payload.get("reference_number"),
            "customer_id": payload["customer_id"],
            "customer_name": "Fake Customer",
            "invoices": copy.deepcopy(payload.get("invoices") or []),
        }
        self.payments.append(payment)
        if self.fail_after_create is not None:
            exc = self.fail_after_create
            self.fail_after_create = None
            raise exc
        return {
            "code": 0,
            "message": "The payment has been added.",
            "payment": copy.deepcopy(payment),
        }


class InMemoryRepository:
    def __init__(self):
        self.previews = {}
        self.recorded = {}
        self.audit_logs = []
        self._lock = asyncio.Lock()

    async def connect(self):
        return None

    async def close(self):
        return None

    async def ping(self):
        return None

    def _expire_pending(self):
        now = datetime.now(timezone.utc)
        for preview in self.previews.values():
            if preview["status"] == "pending" and preview["expires_at"] <= now:
                preview["status"] = "expired"

    async def create_preview(self, record):
        async with self._lock:
            self._expire_pending()
            for preview in self.previews.values():
                if (
                    preview["customer_id"] == record["customer_id"]
                    and preview["bank_ref"].lower() == record["bank_ref"].lower()
                    and preview["status"] in ("pending", "executing", "recorded")
                ):
                    raise DuplicatePreviewError(
                        "An active preview already exists for this customer and bank reference."
                    )
            for payment in self.recorded.values():
                if (
                    payment["bank_ref"].lower() == record["bank_ref"].lower()
                    and payment["status"] in ("pending", "recorded")
                ):
                    raise DuplicatePaymentError(
                        "A payment with bank reference '%s' is already recorded or being recorded."
                        % record["bank_ref"]
                    )
            stored = copy.deepcopy(record)
            self.previews[stored["token_hash"]] = stored

    async def get_preview_by_token_hash(self, token_hash):
        async with self._lock:
            self._expire_pending()
            preview = self.previews.get(token_hash)
            return copy.deepcopy(preview) if preview else None

    async def claim_preview_for_recording(self, token_hash):
        async with self._lock:
            self._expire_pending()
            preview = self.previews.get(token_hash)
            if preview is None:
                raise PreviewNotFoundError(
                    "Preview not found. Create a new preview first."
                )
            status = preview["status"]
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
                raise PreviewFailedError("Preview failed earlier. Create a new preview.")
            if status != "pending":
                from app.errors import PreviewInvalidError

                raise PreviewInvalidError("Preview is not pending.")

            for payment in self.recorded.values():
                if (
                    payment["bank_ref"].lower() == preview["bank_ref"].lower()
                    and payment["status"] in ("pending", "recorded")
                ):
                    raise DuplicatePaymentError(
                        "A payment with bank reference '%s' is already recorded or being recorded."
                        % preview["bank_ref"]
                    )

            record_id = uuid.uuid4()
            idempotency_key = "record:" + str(preview["id"])
            preview["status"] = "executing"
            preview["used_at"] = datetime.now(timezone.utc)
            self.recorded[record_id] = {
                "id": record_id,
                "preview_id": preview["id"],
                "idempotency_key": idempotency_key,
                "customer_id": preview["customer_id"],
                "customer_name": preview.get("customer_name"),
                "bank_ref": preview["bank_ref"],
                "amount": preview["amount"],
                "payment_date": preview["payment_date"],
                "status": "pending",
                "zoho_payment_id": None,
                "zoho_payment_number": None,
                "response": None,
                "failure_reason": None,
                "created_at": datetime.now(timezone.utc),
                "recorded_at": None,
            }
            data = copy.deepcopy(preview)
            data["record_id"] = record_id
            data["record_idempotency_key"] = idempotency_key
            return data

    async def finalize_recording(
        self,
        preview_id,
        record_id,
        zoho_payment_id,
        zoho_payment_number,
        response,
    ):
        async with self._lock:
            for preview in self.previews.values():
                if preview["id"] == preview_id:
                    preview["status"] = "recorded"
                    preview["zoho_payment_id"] = zoho_payment_id
                    preview["zoho_response"] = copy.deepcopy(response or {})
                    preview["used_at"] = preview.get("used_at") or datetime.now(
                        timezone.utc
                    )
            payment = self.recorded.get(record_id)
            if payment:
                payment["status"] = "recorded"
                payment["recorded_at"] = datetime.now(timezone.utc)
                payment["zoho_payment_id"] = zoho_payment_id
                payment["zoho_payment_number"] = zoho_payment_number
                payment["response"] = copy.deepcopy(response or {})

    async def fail_recording(self, preview_id, record_id, reason):
        async with self._lock:
            for preview in self.previews.values():
                if preview["id"] == preview_id:
                    preview["status"] = "failed"
                    preview["failed_at"] = datetime.now(timezone.utc)
                    preview["failure_reason"] = reason
                    preview["used_at"] = preview.get("used_at") or datetime.now(
                        timezone.utc
                    )
            payment = self.recorded.get(record_id)
            if payment:
                payment["status"] = "failed"
                payment["failure_reason"] = reason
                payment["response"] = {"error": reason}

    async def log_audit(self, entry):
        async with self._lock:
            self.audit_logs.append(copy.deepcopy(entry))
