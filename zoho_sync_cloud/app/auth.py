import time

import jwt
from mcp.server.auth.provider import AccessToken

from .config import Settings
from .errors import AuthError

JWT_ALGORITHM = "HS256"


def create_access_token(
    subject: str,
    settings: Settings,
    *,
    scopes: list[str] | None = None,
    ttl_minutes: int | None = None,
) -> str:
    if not settings.mcp_jwt_secret:
        raise AuthError("MCP_JWT_SECRET is not set.")
    now = int(time.time())
    ttl = (ttl_minutes or settings.mcp_token_ttl_minutes) * 60
    token_scopes = scopes or [settings.mcp_required_scope]
    claims = {
        "sub": subject,
        "iss": settings.mcp_jwt_issuer,
        "aud": settings.mcp_jwt_audience,
        "iat": now,
        "nbf": now,
        "exp": now + ttl,
        "scope": " ".join(token_scopes),
    }
    return jwt.encode(claims, settings.mcp_jwt_secret, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str, settings: Settings) -> dict:
    if not settings.mcp_jwt_secret:
        raise AuthError("MCP_JWT_SECRET is not set.")
    try:
        return jwt.decode(
            token,
            settings.mcp_jwt_secret,
            algorithms=[JWT_ALGORITHM],
            audience=settings.mcp_jwt_audience,
            issuer=settings.mcp_jwt_issuer,
            options={"require": ["exp", "iat", "sub", "iss", "aud"]},
        )
    except jwt.PyJWTError as exc:
        raise AuthError("Invalid or expired bearer token.") from exc


def _claims_to_access_token(token: str, claims: dict, settings: Settings) -> AccessToken:
    scopes = str(claims.get("scope") or "").split()
    return AccessToken(
        token=token,
        client_id=str(claims.get("client_id") or claims.get("sub")),
        scopes=scopes,
        expires_at=int(claims["exp"]),
        resource=settings.mcp_resource_url,
        subject=str(claims.get("sub")),
        claims=claims,
    )


class JwtTokenVerifier:
    """Signed bearer token verifier for the MCP Streamable HTTP endpoint."""

    def __init__(self, settings: Settings):
        self.settings = settings

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = decode_access_token(token, self.settings)
        except AuthError:
            return None
        return _claims_to_access_token(token, claims, self.settings)
