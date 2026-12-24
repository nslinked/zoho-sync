import json

from fastapi.testclient import TestClient

from app.auth import create_access_token
from app.config import Settings
from app.main import create_app
from tests.fakes import FakeZoho, InMemoryRepository
from tests.test_service import make_invoices


def make_http_app(*, auth_disabled=False, secret="z" * 40):
    settings = Settings(
        auth_disabled=auth_disabled,
        mcp_jwt_secret=secret,
        mcp_jwt_issuer="https://issuer.example.com",
        mcp_jwt_audience="zoho-sync-mcp",
        mcp_resource_url="https://mcp.example.com/mcp",
        zoho_org_id="org",
        zoho_client_id="client",
        zoho_client_secret="secret",
        zoho_refresh_token="refresh",
    )
    repo = InMemoryRepository()
    zoho = FakeZoho(invoices=make_invoices())
    app = create_app(
        settings,
        repository_factory=lambda _settings: repo,
        zoho_factory=lambda _settings: zoho,
    )
    return app, settings, repo, zoho


def headers(token=None):
    data = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if token:
        data["Authorization"] = f"Bearer {token}"
    return data


def rpc(client, token, method, params=None, rpc_id=1):
    body = {"jsonrpc": "2.0", "id": rpc_id, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=headers(token))


def parse_tool_payload(response):
    result = response.json()["result"]
    assert result["isError"] is False
    return json.loads(result["content"][0]["text"])


def test_health_is_public_and_ready_checks_runtime():
    app, settings, repo, zoho = make_http_app()
    with TestClient(app) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        ready = client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"


def test_mcp_requires_valid_signed_bearer_token():
    app, settings, repo, zoho = make_http_app()
    init_params = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "1.0"},
    }
    with TestClient(app) as client:
        missing = rpc(client, None, "initialize", init_params)
        assert missing.status_code == 401
        assert "Bearer" in missing.headers.get("www-authenticate", "")

        bad = rpc(client, "not-a-token", "initialize", init_params)
        assert bad.status_code == 401

        token = create_access_token("tester", settings)
        ok = rpc(client, token, "initialize", init_params)
        assert ok.status_code == 200
        assert ok.json()["result"]["serverInfo"]["name"] == "zoho-books-mcp"


def test_mcp_rejects_token_without_required_scope():
    app, settings, repo, zoho = make_http_app()
    token = create_access_token("tester", settings, scopes=["other:scope"])
    with TestClient(app) as client:
        response = rpc(
            client,
            token,
            "tools/list",
            {},
        )
        assert response.status_code == 403


def test_tool_allowlist_and_preview_record_flow_over_http():
    app, settings, repo, zoho = make_http_app()
    token = create_access_token("tester", settings)
    with TestClient(app) as client:
        tools_response = rpc(client, token, "tools/list", {})
        assert tools_response.status_code == 200
        tools = tools_response.json()["result"]["tools"]
        names = {tool["name"] for tool in tools}
        assert names == {
            "get_item_price",
            "get_invoice_details",
            "list_open_invoices",
            "get_customer_payments",
            "preview_payment",
            "record_payment",
        }

        preview_response = rpc(
            client,
            token,
            "tools/call",
            {
                "name": "preview_payment",
                "arguments": {
                    "customer_id": "1001",
                    "amount": 120,
                    "payment_date": "2026-12-17",
                    "bank_ref": "HTTP-REF-1",
                },
            },
            rpc_id=2,
        )
        preview = parse_tool_payload(preview_response)
        assert preview["status"] == "preview"
        assert preview["preview_id"].startswith("prev_")
        assert len(zoho.created_payloads) == 0

        record_response = rpc(
            client,
            token,
            "tools/call",
            {
                "name": "record_payment",
                "arguments": {"preview_id": preview["preview_id"]},
            },
            rpc_id=3,
        )
        recorded = parse_tool_payload(record_response)
        assert recorded["recorded"] is True
        assert recorded["zoho_payment_id"] == "5000"
        assert len(zoho.created_payloads) == 1

        assert len(repo.audit_logs) == 2
        assert repo.audit_logs[0]["tool"] == "preview_payment"
        assert repo.audit_logs[0]["outcome"] == "success"
        assert repo.audit_logs[0]["actor"] == "tester"
        assert repo.audit_logs[0]["response_payload"]["preview_id"] == "[redacted]"
        assert repo.audit_logs[1]["tool"] == "record_payment"
        assert repo.audit_logs[1]["request_payload"]["preview_id"] == "[redacted]"

        # Second use of the same preview is refused and audited as an error.
        reuse_response = rpc(
            client,
            token,
            "tools/call",
            {
                "name": "record_payment",
                "arguments": {"preview_id": preview["preview_id"]},
            },
            rpc_id=4,
        )
        reuse_result = reuse_response.json()["result"]
        assert reuse_result["isError"] is True
        assert "preview_already_used" in reuse_result["content"][0]["text"]
        assert len(zoho.created_payloads) == 1
        assert repo.audit_logs[-1]["outcome"] == "error"
        assert repo.audit_logs[-1]["error_code"] == "preview_already_used"


def test_direct_preview_without_confirmation_does_not_write_to_zoho():
    app, settings, repo, zoho = make_http_app(auth_disabled=True)
    with TestClient(app) as client:
        response = rpc(
            client,
            None,
            "tools/call",
            {
                "name": "preview_payment",
                "arguments": {
                    "customer_id": "1001",
                    "amount": 120,
                    "payment_date": "2026-12-17",
                    "bank_ref": "HTTP-REF-2",
                },
            },
        )
        payload = parse_tool_payload(response)
        assert payload["status"] == "preview"
        assert zoho.created_payloads == []
        assert len(repo.recorded) == 0
