import hashlib
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.config import Settings
from app.errors import (
    DuplicatePaymentError,
    DuplicatePreviewError,
    NoOpenInvoicesError,
    PreviewAlreadyUsedError,
    PreviewExpiredError,
    RemainderError,
    StalePreviewError,
    ZohoError,
)
from app.schemas import (
    CustomerIdInput,
    CustomerPaymentsInput,
    GetItemPriceInput,
    InvoiceIdInput,
    PreviewPaymentInput,
    RecordPaymentInput,
)
from app.service import PaymentService
from tests.fakes import FakeZoho, InMemoryRepository


def make_settings(**overrides):
    data = {
        "auth_disabled": True,
        "mcp_jwt_secret": "x" * 40,
        "zoho_org_id": "test-org",
        "zoho_client_id": "client",
        "zoho_client_secret": "secret",
        "zoho_refresh_token": "refresh",
        "preview_ttl_minutes": 15,
    }
    data.update(overrides)
    return Settings(**data)


def make_invoices():
    return [
        {
            "invoice_id": "i1",
            "invoice_number": "INV-001",
            "date": "2026-10-27",
            "due_date": "2026-11-10",
            "status": "overdue",
            "customer_id": "1001",
            "customer_name": "Automat Industries Private Limited",
            "total": 100.0,
            "balance": 100.0,
        },
        {
            "invoice_id": "i2",
            "invoice_number": "INV-002",
            "date": "2026-11-15",
            "due_date": "2026-11-30",
            "status": "sent",
            "customer_id": "1001",
            "customer_name": "Automat Industries Private Limited",
            "total": 50.0,
            "balance": 50.0,
        },
        {
            "invoice_id": "i3",
            "invoice_number": "INV-003",
            "date": "2026-12-05",
            "due_date": "2026-12-20",
            "status": "draft",
            "customer_id": "1001",
            "customer_name": "Automat Industries Private Limited",
            "total": 500.0,
            "balance": 500.0,
        },
        {
            "invoice_id": "i4",
            "invoice_number": "INV-004",
            "date": "2026-12-06",
            "due_date": "2026-12-20",
            "status": "paid",
            "customer_id": "1001",
            "customer_name": "Automat Industries Private Limited",
            "total": 75.0,
            "balance": 0.0,
        },
        {
            "invoice_id": "i5",
            "invoice_number": "INV-005",
            "date": "2026-12-20",
            "due_date": "2027-01-05",
            "status": "sent",
            "customer_id": "1001",
            "customer_name": "Automat Industries Private Limited",
            "total": 200.0,
            "balance": 200.0,
        },
    ]


def make_service(*, invoices=None, payments=None, items=None):
    zoho = FakeZoho(
        invoices=make_invoices() if invoices is None else invoices,
        payments=payments or [],
        items=items
        or [
            {
                "item_id": "item-1",
                "name": "Widget",
                "unit": "pcs",
                "rate": 125.5,
                "purchase_rate": 100,
                "tax_name": "GST",
                "tax_percentage": 18,
            }
        ],
    )
    repo = InMemoryRepository()
    settings = make_settings()
    return PaymentService(repo, zoho, settings), repo, zoho, settings


def preview_input(**overrides):
    data = {
        "customer_id": "1001",
        "amount": Decimal("120.00"),
        "payment_date": date(2026, 12, 17),
        "bank_ref": "S-REF-001",
    }
    data.update(overrides)
    return PreviewPaymentInput(**data)


@pytest.mark.asyncio
async def test_preview_allocates_oldest_first_and_hashes_token():
    service, repo, zoho, settings = make_service()
    result = await service.preview_payment(preview_input())

    assert result["status"] == "preview"
    assert result["amount"] == 120.0
    assert result["applied_total"] == 120.0
    assert result["unapplied_remainder"] == 0.0
    assert [inv["invoice_id"] for inv in result["invoices"]] == ["i1", "i2"]
    assert [inv["amount_applied"] for inv in result["invoices"]] == [100.0, 20.0]
    assert result["expires_in_seconds"] == 15 * 60
    assert result["preview_id"].startswith("prev_")

    assert len(repo.previews) == 1
    stored = next(iter(repo.previews.values()))
    assert stored["status"] == "pending"
    assert stored["token_hash"] == hashlib.sha256(
        result["preview_id"].encode("utf-8")
    ).hexdigest()
    assert stored["token_hash"] != result["preview_id"]
    assert stored["allocations"][0]["amount_applied"] == "100.00"
    assert ("create_customer_payment" not in [c[0] for c in zoho.calls])


@pytest.mark.asyncio
async def test_preview_blocks_duplicate_reference_and_date_amount():
    existing = {
        "payment_id": "p-old",
        "payment_number": "PAY-1",
        "date": "2026-12-01",
        "amount": 10.0,
        "reference_number": "S-REF-001",
        "customer_id": "1001",
        "customer_name": "Automat Industries Private Limited",
    }
    service, repo, zoho, settings = make_service(payments=[existing])

    with pytest.raises(DuplicatePaymentError):
        await service.preview_payment(preview_input())
    assert repo.previews == {}

    other_ref = dict(existing, reference_number="OTHER-REF", date="2026-12-17", amount=120.0)
    service2, repo2, zoho2, settings2 = make_service(payments=[other_ref])
    with pytest.raises(DuplicatePaymentError):
        await service2.preview_payment(preview_input())


@pytest.mark.asyncio
async def test_preview_remainder_requires_allow_remainder():
    service, repo, zoho, settings = make_service()
    with pytest.raises(RemainderError, match="Unapplied remainder"):
        await service.preview_payment(preview_input(amount=Decimal("500.00")))
    assert repo.previews == {}

    result = await service.preview_payment(
        preview_input(amount=Decimal("500.00"), allow_remainder=True)
    )
    assert result["applied_total"] == 150.0
    assert result["unapplied_remainder"] == 350.0


@pytest.mark.asyncio
async def test_preview_requires_invoice_dated_on_or_before_payment_date():
    service, repo, zoho, settings = make_service()
    with pytest.raises(NoOpenInvoicesError):
        await service.preview_payment(preview_input(payment_date=date(2026, 1, 1)))


@pytest.mark.asyncio
async def test_record_payment_success_and_single_use():
    service, repo, zoho, settings = make_service()
    preview = await service.preview_payment(preview_input())
    with pytest.raises(DuplicatePreviewError):
        await service.preview_payment(preview_input())
    recorded = await service.record_payment(
        RecordPaymentInput(preview_id=preview["preview_id"])
    )

    assert recorded["recorded"] is True
    assert recorded["status"] == "recorded"
    assert recorded["zoho_payment_id"] == "5000"
    assert recorded["applied_total"] == 120.0
    assert recorded["recovered_from_zoho_lookup"] is False
    assert len(zoho.created_payloads) == 1
    payload = zoho.created_payloads[0]
    assert payload["customer_id"] == "1001"
    assert payload["payment_mode"] == "banktransfer"
    assert payload["amount"] == 120.0
    assert payload["date"] == "2026-12-17"
    assert payload["reference_number"] == "S-REF-001"
    assert payload["invoices"] == [
        {"invoice_id": "i1", "amount_applied": 100.0},
        {"invoice_id": "i2", "amount_applied": 20.0},
    ]
    assert "account_id" not in payload

    preview_row = next(iter(repo.previews.values()))
    assert preview_row["status"] == "recorded"
    payment_row = next(iter(repo.recorded.values()))
    assert payment_row["status"] == "recorded"
    assert payment_row["zoho_payment_id"] == "5000"

    with pytest.raises(PreviewAlreadyUsedError):
        await service.record_payment(RecordPaymentInput(preview_id=preview["preview_id"]))
    assert len(zoho.created_payloads) == 1

    with pytest.raises(DuplicatePaymentError):
        await service.preview_payment(preview_input())


@pytest.mark.asyncio
async def test_record_payment_deposit_account_is_sent_when_configured():
    service, repo, zoho, settings = make_service()
    service.settings.zoho_default_deposit_account_id = "acct-123"
    preview = await service.preview_payment(preview_input())
    await service.record_payment(RecordPaymentInput(preview_id=preview["preview_id"]))
    assert zoho.created_payloads[0]["account_id"] == "acct-123"


@pytest.mark.asyncio
async def test_record_rechecks_balances_and_blocks_stale_preview():
    service, repo, zoho, settings = make_service()
    preview = await service.preview_payment(preview_input())
    zoho.invoices[0]["balance"] = 90.0

    with pytest.raises(StalePreviewError):
        await service.record_payment(RecordPaymentInput(preview_id=preview["preview_id"]))
    assert zoho.created_payloads == []
    preview_row = next(iter(repo.previews.values()))
    assert preview_row["status"] == "pending"

    # A new older invoice also changes the allocation plan.
    service2, repo2, zoho2, settings2 = make_service()
    preview2 = await service2.preview_payment(preview_input())
    zoho2.invoices.append(
        {
            "invoice_id": "i0",
            "invoice_number": "INV-000",
            "date": "2026-01-01",
            "status": "overdue",
            "customer_id": "1001",
            "customer_name": "Automat Industries Private Limited",
            "total": 10.0,
            "balance": 10.0,
        }
    )
    with pytest.raises(StalePreviewError):
        await service2.record_payment(
            RecordPaymentInput(preview_id=preview2["preview_id"])
        )


@pytest.mark.asyncio
async def test_expired_preview_cannot_record():
    service, repo, zoho, settings = make_service()
    preview = await service.preview_payment(preview_input())
    stored = next(iter(repo.previews.values()))
    stored["expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)

    with pytest.raises(PreviewExpiredError):
        await service.record_payment(RecordPaymentInput(preview_id=preview["preview_id"]))
    assert zoho.created_payloads == []


@pytest.mark.asyncio
async def test_record_recovers_from_ambiguous_zoho_write_via_lookup():
    service, repo, zoho, settings = make_service()
    preview = await service.preview_payment(preview_input())
    zoho.fail_after_create = ZohoError("timeout after send", ambiguous=True)

    result = await service.record_payment(
        RecordPaymentInput(preview_id=preview["preview_id"])
    )
    assert result["recorded"] is True
    assert result["recovered_from_zoho_lookup"] is True
    assert result["zoho_payment_id"] == "5000"
    assert len(zoho.created_payloads) == 1
    assert next(iter(repo.recorded.values()))["status"] == "recorded"


@pytest.mark.asyncio
async def test_record_failure_marks_preview_failed():
    service, repo, zoho, settings = make_service()
    preview = await service.preview_payment(preview_input())
    zoho.fail_after_create = ZohoError("validation rejected", ambiguous=False)
    # Do not append the payment for a clean failure test.
    zoho.payments.clear()
    zoho.fail_after_create = None

    async def reject(payload):
        zoho.created_payloads.append(payload)
        raise ZohoError("HTTP 400 validation", status_code=400, ambiguous=False)

    zoho.create_customer_payment = reject

    with pytest.raises(Exception) as exc_info:
        await service.record_payment(RecordPaymentInput(preview_id=preview["preview_id"]))
    assert "zoho_write_failed" in str(getattr(exc_info.value, "code", ""))
    preview_row = next(iter(repo.previews.values()))
    assert preview_row["status"] == "failed"


@pytest.mark.asyncio
async def test_read_tools_filter_and_normalize():
    service, repo, zoho, settings = make_service(
        payments=[
            {
                "payment_id": "p1",
                "payment_number": "PAY-1",
                "date": "2026-11-20",
                "amount": 75.0,
                "reference_number": "R1",
                "customer_id": "1001",
                "customer_name": "Automat Industries Private Limited",
                "invoices": [
                    {"invoice_id": "i1", "invoice_number": "INV-001", "amount_applied": 75.0}
                ],
            },
            {
                "payment_id": "p2",
                "payment_number": "PAY-2",
                "date": "2026-12-17",
                "amount": 120.0,
                "reference_number": "R2",
                "customer_id": "1001",
                "customer_name": "Automat Industries Private Limited",
                "invoices": [],
            },
        ]
    )
    open_result = await service.list_open_invoices(CustomerIdInput(customer_id="1001"))
    assert open_result["count"] == 3
    assert [inv["invoice_id"] for inv in open_result["invoices"]] == ["i1", "i2", "i5"]

    invoice = await service.get_invoice_details(InvoiceIdInput(invoice_id="i1"))
    assert invoice["invoice_number"] == "INV-001"
    assert invoice["balance"] == 100.0

    payments = await service.get_customer_payments(
        CustomerPaymentsInput(
            customer_id="1001",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 31),
        )
    )
    assert payments["count"] == 1
    assert payments["payments"][0]["payment_id"] == "p2"
    assert payments["payments"][0]["amount"] == 120.0

    item = await service.get_item_price(GetItemPriceInput(item_id="item-1"))
    assert item["rate"] == 125.5
    assert item["pricebook_rate"] is None

    zoho.pricebook_rates[("pb-1", "item-1")] = 111.25
    item2 = await service.get_item_price(
        GetItemPriceInput(item_id="item-1", pricebook_id="pb-1")
    )
    assert item2["pricebook_rate"] == 111.25
