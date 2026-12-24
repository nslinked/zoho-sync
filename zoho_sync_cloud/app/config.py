from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "zoho-sync-cloud"
    environment: str = "development"
    log_level: str = "INFO"
    host: str = "0.0.0.0"
    port: int = 8000

    database_url: str = "postgresql://zoho:zoho@localhost:5432/zoho_sync"

    zoho_dc: str = "in"
    zoho_org_id: str = ""
    zoho_client_id: str = ""
    zoho_client_secret: str = ""
    zoho_refresh_token: str = ""
    zoho_default_deposit_account_id: str | None = None
    zoho_payment_mode: str = "banktransfer"
    zoho_timeout_seconds: float = 30.0
    zoho_max_retries: int = 3
    zoho_rate_limit_sleep_seconds: float = 5.0

    preview_ttl_minutes: int = 15

    auth_disabled: bool = False
    mcp_jwt_secret: str = ""
    mcp_jwt_issuer: str = "https://zoho-sync-cloud.local"
    mcp_jwt_audience: str = "zoho-sync-mcp"
    mcp_token_ttl_minutes: int = 60
    mcp_required_scope: str = "mcp:tools"
    mcp_resource_url: str | None = None
    mcp_stateless_http: bool = True
    mcp_json_response: bool = True

    @property
    def zoho_api_base(self) -> str:
        return f"https://www.zohoapis.{self.zoho_dc}/books/v3"

    @property
    def zoho_accounts_base(self) -> str:
        return f"https://accounts.zoho.{self.zoho_dc}"

    def validate_runtime(self, require_zoho: bool = True) -> None:
        if not self.auth_disabled and len(self.mcp_jwt_secret.encode("utf-8")) < 32:
            raise RuntimeError(
                "MCP_JWT_SECRET must be at least 32 characters when auth is enabled."
            )
        if self.preview_ttl_minutes <= 0:
            raise RuntimeError("PREVIEW_TTL_MINUTES must be greater than zero.")
        if require_zoho:
            missing = [
                name
                for name in (
                    "zoho_org_id",
                    "zoho_client_id",
                    "zoho_client_secret",
                    "zoho_refresh_token",
                )
                if not str(getattr(self, name)).strip()
            ]
            if missing:
                raise RuntimeError("Missing Zoho settings: " + ", ".join(missing))


@lru_cache
def get_settings() -> Settings:
    return Settings()
