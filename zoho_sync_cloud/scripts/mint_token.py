#!/usr/bin/env python3
"""Mint a signed bearer token for the MCP endpoint.

Usage:
    python scripts/mint_token.py --subject local-test
    python scripts/mint_token.py --subject claude-user --ttl-minutes 30
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.auth import create_access_token  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.errors import AuthError  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--subject", default="local-test", help="token subject (user id)")
    parser.add_argument("--ttl-minutes", type=int, default=None, help="token lifetime")
    parser.add_argument(
        "--scope",
        action="append",
        default=None,
        help="scope to include; defaults to MCP_REQUIRED_SCOPE",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    if settings.auth_disabled:
        print(
            "AUTH_DISABLED=true; tokens are not required. "
            "Set AUTH_DISABLED=false to use bearer authentication.",
            file=sys.stderr,
        )
    try:
        token = create_access_token(
            args.subject,
            settings,
            scopes=args.scope,
            ttl_minutes=args.ttl_minutes,
        )
    except AuthError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
