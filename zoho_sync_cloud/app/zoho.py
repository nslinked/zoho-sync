import asyncio
import logging
import time
from typing import Any
from urllib.parse import quote

import httpx

from .config import Settings
from .errors import ZohoDailyLimitError, ZohoError

logger = logging.getLogger(__name__)

DAILY_LIMIT_CODE = 45
TOKEN_REFRESH_MARGIN_SECONDS = 300
PER_PAGE = 200


class ZohoClient:
    """Least-privilege Zoho Books REST client.

    Only read endpoints used by the allowlisted tools and customer payment
    creation are implemented. There are no delete or admin operations.
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self._client: httpx.AsyncClient | None = None
        self._access_token: str | None = None
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()

    async def start(self) -> "ZohoClient":
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.settings.zoho_api_base,
                timeout=self.settings.zoho_timeout_seconds,
            )
        return self

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise ZohoError("Zoho client is not started.")
        return self._client

    def _invalidate_token(self) -> None:
        self._access_token = None
        self._token_expires_at = 0.0

    async def _mint_token(self) -> None:
        client = self._ensure_client()
        token_url = f"{self.settings.zoho_accounts_base}/oauth/v2/token"
        form = {
            "grant_type": "refresh_token",
            "refresh_token": self.settings.zoho_refresh_token,
            "client_id": self.settings.zoho_client_id,
            "client_secret": self.settings.zoho_client_secret,
        }
        try:
            response = await client.post(token_url, data=form)
        except httpx.TimeoutException as exc:
            raise ZohoError("Zoho token refresh timed out.", ambiguous=True) from exc
        except httpx.HTTPError as exc:
            raise ZohoError(f"Zoho token refresh failed: {exc}", ambiguous=True) from exc

        if response.status_code == 429:
            raise ZohoError(
                "Zoho token refresh rate limited.", status_code=429, ambiguous=True
            )
        if response.status_code >= 500:
            raise ZohoError(
                f"Zoho token refresh failed with HTTP {response.status_code}.",
                status_code=response.status_code,
                ambiguous=True,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise ZohoError(
                f"Zoho token refresh returned HTTP {response.status_code} without JSON.",
                status_code=response.status_code,
            ) from exc

        if response.status_code >= 400 or "access_token" not in payload:
            safe = {
                key: payload.get(key)
                for key in ("error", "error_description", "code", "message")
                if key in payload
            }
            raise ZohoError(
                f"Zoho token refresh failed: {safe}", status_code=response.status_code
            )

        self._access_token = str(payload["access_token"])
        self._token_expires_at = time.time() + int(payload.get("expires_in", 3600))

    async def _get_token(self) -> str:
        now = time.time()
        if self._access_token and now < self._token_expires_at - TOKEN_REFRESH_MARGIN_SECONDS:
            return self._access_token
        async with self._token_lock:
            now = time.time()
            if self._access_token and now < self._token_expires_at - TOKEN_REFRESH_MARGIN_SECONDS:
                return self._access_token
            await self._mint_token()
            if not self._access_token:
                raise ZohoError("Zoho token refresh returned no access token.")
            return self._access_token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> dict[str, Any]:
        client = self._ensure_client()
        max_attempts = max(1, self.settings.zoho_max_retries + 1)
        auth_retry_used = False
        attempt = 0

        while attempt < max_attempts:
            token = await self._get_token()
            query = {"organization_id": self.settings.zoho_org_id}
            if params:
                query.update({k: v for k, v in params.items() if v is not None})
            headers = {"Authorization": "Zoho-oauthtoken " + token}
            try:
                response = await client.request(
                    method, path, params=query, json=json_body, headers=headers
                )
            except httpx.TimeoutException as exc:
                raise ZohoError(
                    f"Zoho request timed out: {method} {path}", ambiguous=True
                ) from exc
            except httpx.HTTPError as exc:
                raise ZohoError(
                    f"Zoho request failed: {method} {path}: {exc}", ambiguous=True
                ) from exc

            if response.status_code == 401 and not auth_retry_used:
                auth_retry_used = True
                self._invalidate_token()
                continue

            if response.status_code == 429:
                attempt += 1
                if attempt >= max_attempts:
                    raise ZohoError(
                        "Zoho rate limit persisted after retries.",
                        status_code=429,
                        ambiguous=True,
                    )
                await asyncio.sleep(
                    self.settings.zoho_rate_limit_sleep_seconds * attempt
                )
                continue

            try:
                payload = response.json()
            except ValueError as exc:
                if response.status_code >= 500:
                    raise ZohoError(
                        f"Zoho returned HTTP {response.status_code} without JSON.",
                        status_code=response.status_code,
                        ambiguous=True,
                    ) from exc
                raise ZohoError(
                    f"Zoho returned HTTP {response.status_code} without JSON.",
                    status_code=response.status_code,
                ) from exc

            code = payload.get("code") if isinstance(payload, dict) else None
            if response.status_code >= 500:
                message = payload.get("message") if isinstance(payload, dict) else None
                raise ZohoError(
                    f"Zoho HTTP {response.status_code}: {message or 'server error'}",
                    status_code=response.status_code,
                    zoho_code=code,
                    ambiguous=True,
                )

            if response.status_code >= 400 or code not in (0, None):
                if code == DAILY_LIMIT_CODE:
                    raise ZohoDailyLimitError(
                        (payload.get("message") if isinstance(payload, dict) else None)
                        or "Zoho daily API limit reached.",
                        status_code=response.status_code,
                        zoho_code=code,
                    )
                message = (
                    payload.get("message") if isinstance(payload, dict) else str(payload)
                )
                raise ZohoError(
                    f"Zoho API error (HTTP {response.status_code}, code={code}): {message}",
                    status_code=response.status_code,
                    zoho_code=code,
                )
            if not isinstance(payload, dict):
                raise ZohoError("Zoho returned an unexpected response shape.")
            return payload

        raise ZohoError("Zoho request failed after retries.", ambiguous=True)

    async def get_item(self, item_id: str) -> dict[str, Any]:
        data = await self._request("GET", f"/items/{quote(str(item_id), safe='')}")
        item = data.get("item")
        if not isinstance(item, dict):
            raise ZohoError(f"Item {item_id} was not found in Zoho Books.")
        return item

    async def get_pricebook_rate(
        self, item_id: str, pricebook_id: str, customer_id: str | None = None
    ) -> dict[str, Any]:
        params = {
            "pricebook_id": pricebook_id,
            "item_ids": item_id,
            "sales_or_purchase_type": "sales",
        }
        if customer_id:
            params["customer_id"] = customer_id
        return await self._request("GET", "/items/pricebookrate", params=params)

    async def get_invoice(self, invoice_id: str) -> dict[str, Any]:
        data = await self._request(
            "GET", f"/invoices/{quote(str(invoice_id), safe='')}"
        )
        invoice = data.get("invoice")
        if not isinstance(invoice, dict):
            raise ZohoError(f"Invoice {invoice_id} was not found in Zoho Books.")
        return invoice

    async def list_invoices(self, customer_id: str) -> list[dict[str, Any]]:
        invoices: list[dict[str, Any]] = []
        page = 1
        while True:
            data = await self._request(
                "GET",
                "/invoices",
                params={"customer_id": customer_id, "per_page": PER_PAGE, "page": page},
            )
            batch = data.get("invoices") or []
            invoices.extend(batch)
            if not batch or not (data.get("page_context") or {}).get("has_more_page"):
                break
            page += 1
        return invoices

    async def list_customer_payments(self, customer_id: str) -> list[dict[str, Any]]:
        payments: list[dict[str, Any]] = []
        page = 1
        while True:
            data = await self._request(
                "GET",
                "/customerpayments",
                params={"customer_id": customer_id, "per_page": PER_PAGE, "page": page},
            )
            batch = data.get("customerpayments") or []
            payments.extend(batch)
            if not batch or not (data.get("page_context") or {}).get("has_more_page"):
                break
            page += 1
        return payments

    async def create_customer_payment(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/customerpayments", json_body=payload)
