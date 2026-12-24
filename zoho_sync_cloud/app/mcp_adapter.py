import logging
import time
import uuid
from typing import Any

from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl, ValidationError

from .auth import JwtTokenVerifier
from .config import Settings
from .errors import AppError, ServiceUnavailableError, ValidationAppError
from .schemas import (
    CustomerIdInput,
    CustomerPaymentsInput,
    GetItemPriceInput,
    InvoiceIdInput,
    PreviewPaymentInput,
    RecordPaymentInput,
)


logger = logging.getLogger(__name__)


class Runtime:
    def __init__(self, *, settings: Settings, repository, zoho, service):
        self.settings = settings
        self.repository = repository
        self.zoho = zoho
        self.service = service


def _current_actor() -> str:
    try:
        from mcp.server.auth.middleware.auth_context import get_access_token

        token = get_access_token()
        if token is not None:
            return token.subject or token.client_id or "mcp-client"
    except Exception:
        pass
    return "local-dev"


def _redact(value: Any) -> Any:
    secret_keys = {
        "preview_id",
        "token",
        "access_token",
        "refresh_token",
        "client_secret",
        "authorization",
        "password",
    }
    if isinstance(value, dict):
        return {
            key: "[redacted]" if str(key).lower() in secret_keys else _redact(val)
            for key, val in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _validate(model_cls, **kwargs):
    try:
        return model_cls(**kwargs)
    except ValidationError as exc:
        parts = []
        for error in exc.errors():
            location = ".".join(str(part) for part in error.get("loc", ()))
            message = error.get("msg", "invalid value")
            parts.append(f"{location}: {message}" if location else message)
        raise ValidationAppError("; ".join(parts)) from exc


def build_mcp_server(get_runtime, settings: Settings) -> MCPServer:
    log_level = settings.log_level.upper()
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        log_level = "INFO"

    server_kwargs: dict[str, Any] = {
        "name": "zoho-books-mcp",
        "title": "Zoho Books Payments",
        "description": (
            "Deterministic Zoho Books tools for item prices, invoices, customer "
            "payments, and confirmation-gated payment recording."
        ),
        "instructions": (
            "Use read tools to look up Zoho Books data. For a payment, always call "
            "preview_payment first and show the allocation to the user. Call "
            "record_payment with the preview_id only after the user explicitly "
            "confirms. Never retry a used or expired preview; create a new preview."
        ),
        "version": "1.0.0",
        "log_level": log_level,
    }

    if not settings.auth_disabled:
        resource_url = (
            AnyHttpUrl(settings.mcp_resource_url)
            if settings.mcp_resource_url
            else None
        )
        scopes = (
            [settings.mcp_required_scope]
            if settings.mcp_required_scope
            else None
        )
        server_kwargs["token_verifier"] = JwtTokenVerifier(settings)
        server_kwargs["auth"] = AuthSettings(
            issuer_url=AnyHttpUrl(settings.mcp_jwt_issuer),
            resource_server_url=resource_url,
            required_scopes=scopes,
            scopes_supported=scopes,
            validate_token_resource=False,
        )

    mcp = MCPServer(**server_kwargs)

    read_annotations = ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
    write_annotations = ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    )

    async def _safe_audit(
        runtime: Runtime | None,
        *,
        request_id: str,
        actor: str,
        tool: str,
        request_payload: dict[str, Any],
        response_payload: Any,
        outcome: str,
        error_code: str | None,
        started: float,
    ) -> None:
        if runtime is None:
            return
        try:
            resource_id = None
            if isinstance(response_payload, dict):
                resource_id = str(
                    response_payload.get("zoho_payment_id")
                    or response_payload.get("invoice_id")
                    or response_payload.get("item_id")
                    or request_payload.get("customer_id")
                    or ""
                ) or None
            await runtime.repository.log_audit(
                {
                    "request_id": request_id,
                    "actor": actor,
                    "tool": tool,
                    "action": "call",
                    "resource_id": resource_id,
                    "request_payload": _redact(request_payload),
                    "response_payload": _redact(response_payload),
                    "outcome": outcome,
                    "error_code": error_code,
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                }
            )
        except Exception:
            logger.exception(
                "Audit log write failed for tool=%s request_id=%s", tool, request_id
            )

    async def _execute_tool(
        tool: str, request_payload: dict[str, Any], func
    ) -> dict[str, Any]:
        started = time.perf_counter()
        request_id = uuid.uuid4().hex
        actor = _current_actor()
        runtime: Runtime | None = None
        try:
            runtime = get_runtime()
            result = await func(runtime)
        except AppError as exc:
            await _safe_audit(
                runtime,
                request_id=request_id,
                actor=actor,
                tool=tool,
                request_payload=request_payload,
                response_payload=None,
                outcome="error",
                error_code=exc.code,
                started=started,
            )
            raise ToolError(f"{exc.code}: {exc}") from exc
        except Exception as exc:
            await _safe_audit(
                runtime,
                request_id=request_id,
                actor=actor,
                tool=tool,
                request_payload=request_payload,
                response_payload=None,
                outcome="error",
                error_code="internal_error",
                started=started,
            )
            logger.exception(
                "Unhandled tool error: tool=%s request_id=%s", tool, request_id
            )
            raise ToolError("internal_error: unexpected server error") from exc

        await _safe_audit(
            runtime,
            request_id=request_id,
            actor=actor,
            tool=tool,
            request_payload=request_payload,
            response_payload=result,
            outcome="success",
            error_code=None,
            started=started,
        )
        return result

    @mcp.tool(
        name="get_item_price",
        description=(
            "Get an item's base rate and optionally its sales pricebook rate. "
            "Provide item_id; provide pricebook_id to look up a pricebook override."
        ),
        annotations=read_annotations,
    )
    async def get_item_price(
        item_id: str, pricebook_id: str | None = None
    ) -> dict[str, Any]:
        payload = {"item_id": item_id, "pricebook_id": pricebook_id}

        async def run(runtime: Runtime):
            request = _validate(
                GetItemPriceInput, item_id=item_id, pricebook_id=pricebook_id
            )
            return await runtime.service.get_item_price(request)

        return await _execute_tool("get_item_price", payload, run)

    @mcp.tool(
        name="get_invoice_details",
        description="Get full details and current balance for one Zoho Books invoice.",
        annotations=read_annotations,
    )
    async def get_invoice_details(invoice_id: str) -> dict[str, Any]:
        payload = {"invoice_id": invoice_id}

        async def run(runtime: Runtime):
            request = _validate(InvoiceIdInput, invoice_id=invoice_id)
            return await runtime.service.get_invoice_details(request)

        return await _execute_tool("get_invoice_details", payload, run)

    @mcp.tool(
        name="list_open_invoices",
        description=(
            "List open invoices for a customer, sorted oldest first. Draft, void, "
            "and fully paid invoices are excluded."
        ),
        annotations=read_annotations,
    )
    async def list_open_invoices(customer_id: str) -> dict[str, Any]:
        payload = {"customer_id": customer_id}

        async def run(runtime: Runtime):
            request = _validate(CustomerIdInput, customer_id=customer_id)
            return await runtime.service.list_open_invoices(request)

        return await _execute_tool("list_open_invoices", payload, run)

    @mcp.tool(
        name="get_customer_payments",
        description=(
            "List customer payments from Zoho Books for a customer, with optional "
            "inclusive from_date and to_date filters (YYYY-MM-DD)."
        ),
        annotations=read_annotations,
    )
    async def get_customer_payments(
        customer_id: str,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> dict[str, Any]:
        payload = {
            "customer_id": customer_id,
            "from_date": from_date,
            "to_date": to_date,
        }

        async def run(runtime: Runtime):
            request = _validate(
                CustomerPaymentsInput,
                customer_id=customer_id,
                from_date=from_date,
                to_date=to_date,
            )
            return await runtime.service.get_customer_payments(request)

        return await _execute_tool("get_customer_payments", payload, run)

    @mcp.tool(
        name="preview_payment",
        description=(
            "Simulate a customer payment. Allocates oldest invoice first, checks "
            "duplicates, stores a draft preview, and returns a short-lived "
            "preview_id. Sends nothing to Zoho Books. Show the preview to the user "
            "and ask for explicit confirmation before record_payment."
        ),
        annotations=write_annotations,
    )
    async def preview_payment(
        customer_id: str,
        amount: float,
        payment_date: str,
        bank_ref: str,
        allow_remainder: bool = False,
    ) -> dict[str, Any]:
        payload = {
            "customer_id": customer_id,
            "amount": amount,
            "payment_date": payment_date,
            "bank_ref": bank_ref,
            "allow_remainder": allow_remainder,
        }

        async def run(runtime: Runtime):
            request = _validate(
                PreviewPaymentInput,
                customer_id=customer_id,
                amount=amount,
                payment_date=payment_date,
                bank_ref=bank_ref,
                allow_remainder=allow_remainder,
            )
            return await runtime.service.preview_payment(request)

        return await _execute_tool("preview_payment", payload, run)

    @mcp.tool(
        name="record_payment",
        description=(
            "Record the customer payment from a confirmed preview. Validates that "
            "the preview_id is unexpired and unused, re-checks current Zoho invoice "
            "balances and duplicates, then creates the customer payment in Zoho "
            "Books. Call only after the user explicitly confirms the preview."
        ),
        annotations=write_annotations,
    )
    async def record_payment(preview_id: str) -> dict[str, Any]:
        payload = {"preview_id": preview_id}

        async def run(runtime: Runtime):
            request = _validate(RecordPaymentInput, preview_id=preview_id)
            return await runtime.service.record_payment(request)

        return await _execute_tool("record_payment", payload, run)

    return mcp
