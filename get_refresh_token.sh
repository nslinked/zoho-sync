#!/bin/bash
# Step 2 of Zoho setup: trade a one-time grant code for a permanent refresh token.
# Usage: ./get_refresh_token.sh '<grant_code>'
set -uo pipefail
cd "$(dirname "$0")"

set -a; . ./.env; set +a

CODE="${1:-}"
if [ -z "$CODE" ]; then
  echo "usage: ./get_refresh_token.sh '<grant_code>'"
  exit 1
fi

RESP=$(curl -sS -X POST "https://accounts.zoho.${ZOHO_DC}/oauth/v2/token" \
  --data-urlencode "grant_type=authorization_code" \
  --data-urlencode "code=${CODE}" \
  --data-urlencode "client_id=${ZOHO_CLIENT_ID}" \
  --data-urlencode "client_secret=${ZOHO_CLIENT_SECRET}")

printf '%s' "$RESP" > .oauth_response.json
chmod 600 .oauth_response.json

python3 - "$RESP" <<'PY'
import json, sys
raw = sys.argv[1]
try:
    d = json.loads(raw)
except Exception:
    print("NOT JSON. Raw response was:")
    print(raw)
    sys.exit(1)

if "refresh_token" in d:
    with open(".refresh_token", "w") as f:
        f.write(d["refresh_token"])
    import os
    os.chmod(".refresh_token", 0o600)
    print("SUCCESS — refresh token saved to .refresh_token")
    print("scope     :", d.get("scope", "(not reported)"))
    print("token type:", d.get("token_type", "(not reported)"))
    print("expires in:", d.get("expires_in", "?"), "seconds (access token only)")
else:
    print("FAILED — no refresh_token in response")
    print(json.dumps(d, indent=2))
    sys.exit(1)
PY
