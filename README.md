# Zoho Challans Sync

Sync Zoho Books delivery challans, invoices, and their line items into a local
SQLite database.

## Requirements

- Python 3
- A Zoho Books organization and OAuth credentials

The script uses Python's standard library. If `certifi` is installed, it uses
its CA certificate bundle; otherwise it uses the system certificate store.

## Configuration

Create a `.env` file in this directory with `ZOHO_DC`, `ZOHO_ORG_ID`,
`ZOHO_CLIENT_ID`, and `ZOHO_CLIENT_SECRET`. Keep this file and the refresh token
private; they are excluded from Git.

If you need to obtain a refresh token, provide a Zoho authorization grant code:

```sh
./get_refresh_token.sh '<grant_code>'
```

The script saves the token to `.refresh_token`.

## Run

```sh
python3 sync.py
```

The sync stores data in `challans.db` next to the script. It uses Zoho Books
read endpoints for document data and the OAuth endpoint to refresh its access
token. The local database is excluded from Git.
