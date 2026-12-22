#!/usr/bin/env python3
"""
Sync Zoho Books delivery challans + invoices (and their line items) into challans.db.

Sync uses only GET requests against Books. The Books.post helper is for separate
write tools (for example record_payment.py). OAuth token minting is the only
POST made by sync itself.

Usage: python3 sync.py
"""

import json
import os
import ssl
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SINCE_DATE = "2026-04-01"          # only documents dated on/after this are synced (FY 2026-27 start)
PER_PAGE = 200
MAX_DETAIL_CALLS_BEFORE_ASKING = 800
RATE_LIMIT_SLEEP = 30              # seconds to wait on HTTP 429
DAILY_LIMIT_CODE = 45              # Zoho "daily API limit exceeded"

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(HERE, ".env")
RT_PATH = os.path.join(HERE, ".refresh_token")
TOKEN_CACHE_PATH = os.path.join(HERE, ".access_token.json")
TOKEN_REFRESH_MARGIN = 300           # refresh 5 minutes before the 1-hour expiry
DB_PATH = os.path.join(HERE, "challans.db")

# ---------------------------------------------------------------- http plumbing

try:
    import certifi
    SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:                  # system python usually has a working store
    SSL_CTX = ssl.create_default_context()


def load_env(path):
    out = {}
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


ENV = load_env(ENV_PATH)
DC = ENV["ZOHO_DC"]
ORG = ENV["ZOHO_ORG_ID"]
API_BASE = "https://www.zohoapis.%s/books/v3" % DC
TOKEN_URL = "https://accounts.zoho.%s/oauth/v2/token" % DC


class DailyLimitReached(Exception):
    pass


class ZohoError(Exception):
    pass


def http_json(url, data=None, headers=None, retries=5):
    """GET/POST json with 429 backoff. Never logs tokens."""
    attempt = 0
    while True:
        req = urllib.request.Request(url, data=data, headers=headers or {})
        try:
            with urllib.request.urlopen(req, context=SSL_CTX, timeout=90) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if e.code == 429:
                attempt += 1
                if attempt > retries:
                    raise ZohoError("HTTP 429 persisted after %d retries" % retries)
                print("  HTTP 429 rate limit — waiting %ds (retry %d/%d)"
                      % (RATE_LIMIT_SLEEP, attempt, retries), flush=True)
                time.sleep(RATE_LIMIT_SLEEP)
                continue
            if e.code == 401:
                raise  # caller refreshes the token and retries
            try:
                parsed = json.loads(body)
            except Exception:
                raise ZohoError("HTTP %d: %s" % (e.code, body[:300]))
            if parsed.get("code") == DAILY_LIMIT_CODE:
                raise DailyLimitReached(parsed.get("message", "daily limit"))
            raise ZohoError("HTTP %d code=%s message=%s"
                            % (e.code, parsed.get("code"), parsed.get("message")))


class Books:
    def __init__(self):
        self._token = None
        self._expires_at = 0.0

    def _load_cached_token(self):
        try:
            with open(TOKEN_CACHE_PATH) as fh:
                cached = json.load(fh)
            if cached.get("dc") != DC:
                return
            token = cached.get("access_token")
            expires_at = float(cached.get("expires_at") or 0)
            if token and time.time() < expires_at - TOKEN_REFRESH_MARGIN:
                self._token = token
                self._expires_at = expires_at
        except (OSError, ValueError, TypeError):
            pass

    def _save_cached_token(self):
        tmp = TOKEN_CACHE_PATH + ".tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump({"dc": DC, "access_token": self._token,
                           "expires_at": self._expires_at}, fh)
            os.replace(tmp, TOKEN_CACHE_PATH)
            os.chmod(TOKEN_CACHE_PATH, 0o600)
        except OSError:
            pass

    def _mint(self):
        body = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": open(RT_PATH).read().strip(),
            "client_id": ENV["ZOHO_CLIENT_ID"],
            "client_secret": ENV["ZOHO_CLIENT_SECRET"],
        }).encode()
        d = http_json(TOKEN_URL, data=body)
        if "access_token" not in d:
            raise ZohoError("token refresh failed: %s" % {k: v for k, v in d.items()
                                                          if k not in ("access_token",)})
        self._token = d["access_token"]
        self._expires_at = time.time() + int(d.get("expires_in", 3600))
        self._save_cached_token()

    def _headers(self):
        if self._token is None:
            self._load_cached_token()
        if self._token is None or time.time() >= self._expires_at - TOKEN_REFRESH_MARGIN:
            self._mint()
        return {"Authorization": "Zoho-oauthtoken " + self._token}

    def get(self, path, params=None):
        q = {"organization_id": ORG}
        q.update(params or {})
        url = "%s%s?%s" % (API_BASE, path, urllib.parse.urlencode(q))
        try:
            return http_json(url, headers=self._headers())
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise
            self._mint()                                  # token expired early
            return http_json(url, headers=self._headers())

    def post(self, path, payload=None, params=None):
        q = {"organization_id": ORG}
        q.update(params or {})
        url = "%s%s?%s" % (API_BASE, path, urllib.parse.urlencode(q))
        body = (b"" if payload is None else
                json.dumps(payload, ensure_ascii=False).encode("utf-8"))

        def headers():
            h = dict(self._headers())
            h["Content-Type"] = "application/json;charset=UTF-8"
            return h

        try:
            return http_json(url, data=body, headers=headers())
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise
            self._mint()                                  # token expired early
            return http_json(url, data=body, headers=headers())


def check_payload(d, what):
    code = d.get("code")
    if code == DAILY_LIMIT_CODE:
        raise DailyLimitReached(d.get("message", "daily limit"))
    if code not in (0, None):
        raise ZohoError("%s: code=%s message=%s" % (what, code, d.get("message")))
    return d


# ------------------------------------------------------------------ database

SCHEMA = """
CREATE TABLE IF NOT EXISTS challans (
    id             TEXT PRIMARY KEY,
    number         TEXT,
    date           TEXT,
    status         TEXT,
    challan_status TEXT,
    invoiced_status TEXT,
    customer_name  TEXT,
    modified       TEXT,
    raw            TEXT
);
CREATE TABLE IF NOT EXISTS challan_items (
    challan_id  TEXT    NOT NULL,
    line_no     INTEGER NOT NULL,
    item_id     TEXT,
    item_name   TEXT,
    description TEXT,
    qty         REAL,
    unit        TEXT,
    raw         TEXT,
    PRIMARY KEY (challan_id, line_no)
);
CREATE TABLE IF NOT EXISTS invoices (
    id            TEXT PRIMARY KEY,
    number        TEXT,
    date          TEXT,
    due_date      TEXT,
    status        TEXT,
    customer_name TEXT,
    total         REAL,
    modified      TEXT,
    raw           TEXT
);
CREATE TABLE IF NOT EXISTS invoice_items (
    invoice_id  TEXT    NOT NULL,
    line_no     INTEGER NOT NULL,
    item_id     TEXT,
    item_name   TEXT,
    description TEXT,
    qty         REAL,
    rate        REAL,
    amount      REAL,
    raw         TEXT,
    PRIMARY KEY (invoice_id, line_no)
);
"""


def open_db():
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    con.commit()
    return con


def num(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False)


def stored_modified(con, table, doc_id):
    row = con.execute("SELECT modified FROM %s WHERE id=?" % table, (doc_id,)).fetchone()
    return row[0] if row else None


def save_challan(con, det):
    cid = str(det["deliverychallan_id"])
    with con:                                              # one transaction per doc
        con.execute(
            "INSERT OR REPLACE INTO challans "
            "(id,number,date,status,challan_status,invoiced_status,customer_name,modified,raw) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (cid, det.get("deliverychallan_number"), det.get("date"), det.get("status"),
             det.get("challan_status"), det.get("invoiced_status"), det.get("customer_name"),
             det.get("last_modified_time"), dumps(det)))
        con.execute("DELETE FROM challan_items WHERE challan_id=?", (cid,))
        for i, li in enumerate(det.get("line_items") or [], start=1):
            con.execute(
                "INSERT INTO challan_items "
                "(challan_id,line_no,item_id,item_name,description,qty,unit,raw) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (cid, i, li.get("item_id"), li.get("name"), li.get("description"),
                 num(li.get("quantity")), li.get("unit"), dumps(li)))


def save_invoice(con, det):
    iid = str(det["invoice_id"])
    with con:
        con.execute(
            "INSERT OR REPLACE INTO invoices "
            "(id,number,date,due_date,status,customer_name,total,modified,raw) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (iid, det.get("invoice_number"), det.get("date"), det.get("due_date"),
             det.get("status"), det.get("customer_name"), num(det.get("total")),
             det.get("last_modified_time"), dumps(det)))
        con.execute("DELETE FROM invoice_items WHERE invoice_id=?", (iid,))
        for i, li in enumerate(det.get("line_items") or [], start=1):
            con.execute(
                "INSERT INTO invoice_items "
                "(invoice_id,line_no,item_id,item_name,description,qty,rate,amount,raw) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (iid, i, li.get("item_id"), li.get("name"), li.get("description"),
                 num(li.get("quantity")), num(li.get("rate")), num(li.get("item_total")),
                 dumps(li)))


# -------------------------------------------------------------------- listing

def list_all(api, module):
    """Page through a Books list endpoint. Returns every record on/after SINCE_DATE."""
    out, page, skipped_old = [], 1, 0
    while True:
        d = check_payload(api.get("/" + module, {"per_page": PER_PAGE, "page": page,
                                                 "date_start": SINCE_DATE}), module)
        recs = d.get(module) or []
        for r in recs:
            date = (r.get("date") or "")[:10]
            if date and date < SINCE_DATE:                 # belt and braces
                skipped_old += 1
                continue
            out.append(r)
        ctx = d.get("page_context") or {}
        if not ctx.get("has_more_page"):
            break
        page += 1
    if skipped_old:
        print("  note: %s — %d record(s) older than %s ignored" % (module, skipped_old, SINCE_DATE))
    return out


def plan(con, module, table, recs):
    """Decide which records need a detail call."""
    todo, no_lmt = [], 0
    for r in recs:
        doc_id = r.get("deliverychallan_id") or r.get("invoice_id")
        lmt = r.get("last_modified_time")
        if lmt is None:
            no_lmt += 1
            todo.append(r)
            continue
        if stored_modified(con, table, str(doc_id)) != lmt:
            todo.append(r)
    return todo, no_lmt


def sync_module(api, con, module, table, detail_key, id_key, save):
    recs = list_all(api, module)
    todo, no_lmt = plan(con, module, table, recs)
    print("%-16s found %4d · detail calls needed %4d" % (module, len(recs), len(todo)), flush=True)
    if no_lmt:
        print("  WARNING: %d %s list record(s) have no last_modified_time; "
              "they will be re-fetched on every run." % (no_lmt, module))
    return todo


def run_fetch(api, con, module, todo, detail_key, id_key, save, label):
    done = 0
    total = len(todo)
    for r in todo:
        doc_id = r.get(id_key)
        d = check_payload(api.get("/%s/%s" % (module, doc_id)), module + "/detail")
        det = d.get(detail_key)
        if not det:
            raise ZohoError("%s detail missing key %r for id %s" % (module, detail_key, doc_id))
        date = (det.get("date") or "")[:10]
        if date and date < SINCE_DATE:
            done += 1
            continue
        save(con, det)
        done += 1
        if done % 25 == 0 or done == total:
            print("  %s %d/%d" % (label, done, total), flush=True)


# ----------------------------------------------------------------------- main

def main():
    con = open_db()
    api = Books()

    print("Zoho Books sync → %s" % DB_PATH)
    print("org %s · since %s · all statuses" % (ORG, SINCE_DATE))
    print()

    ch_todo = sync_module(api, con, "deliverychallans", "challans",
                          "deliverychallan", "deliverychallan_id", save_challan)
    in_todo = sync_module(api, con, "invoices", "invoices",
                          "invoice", "invoice_id", save_invoice)

    needed = len(ch_todo) + len(in_todo)
    print()
    print("total detail calls needed: %d" % needed)
    if needed > MAX_DETAIL_CALLS_BEFORE_ASKING:
        print("STOP: %d detail calls exceeds the %d limit. Nothing fetched."
              % (needed, MAX_DETAIL_CALLS_BEFORE_ASKING))
        print("Re-run after confirming, or raise MAX_DETAIL_CALLS_BEFORE_ASKING.")
        return 2

    if needed:
        print()
        run_fetch(api, con, "deliverychallans", ch_todo, "deliverychallan",
                  "deliverychallan_id", save_challan, "challans")
        run_fetch(api, con, "invoices", in_todo, "invoice",
                  "invoice_id", save_invoice, "invoices")

    print()
    for table in ("challans", "challan_items", "invoices", "invoice_items"):
        n = con.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
        print("  %-13s %5d rows" % (table, n))
    for table in ("challans", "invoices"):
        row = con.execute("SELECT MIN(date), MAX(date) FROM %s" % table).fetchone()
        print("  %-13s dates %s → %s" % (table, row[0], row[1]))
    con.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DailyLimitReached as e:
        print("\nSTOP: Zoho daily API limit reached (code %d): %s"
              % (DAILY_LIMIT_CODE, e))
        sys.exit(3)
    except ZohoError as e:
        print("\nERROR: %s" % e)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\ninterrupted — completed documents are saved; re-run to resume.")
        sys.exit(130)
