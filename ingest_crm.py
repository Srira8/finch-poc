import json
import sqlite3
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

BASE_URL = "http://localhost:8787/v1/crm/contacts"
OWNER = "northwind"
DB_PATH = "events.db"
MAX_RETRIES = 5
REQUEST_TIMEOUT = 30


def normalize_bool(value):
    if value is None:
        return None
    if value is True or value == 1 or (isinstance(value, str) and value.strip().lower() in ("true", "yes", "1")):
        return True
    if value is False or value == 0 or (isinstance(value, str) and value.strip().lower() in ("false", "no", "0")):
        return False
    return None


def fetch_page(cursor=None):
    params = {"owner": OWNER}
    if cursor:
        params["cursor"] = cursor
    url = f"{BASE_URL}?{urlencode(params)}"

    retries = 0
    delay = 1.0
    while True:
        try:
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                raw = resp.read()
            return json.loads(raw.decode()), retries
        except urllib.error.HTTPError as e:
            if e.code in (429,) or 500 <= e.code < 600:
                if retries >= MAX_RETRIES:
                    raise RuntimeError(f"Page failed after {MAX_RETRIES} retries: HTTP {e.code}") from e
                retry_after = e.headers.get("Retry-After")
                wait = float(retry_after) if retry_after else delay
                time.sleep(wait)
                delay = min(delay * 2, 60)
                retries += 1
            else:
                raise
        except (urllib.error.URLError, OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
            if retries >= MAX_RETRIES:
                raise RuntimeError(f"Page failed after {MAX_RETRIES} retries: {e}") from e
            time.sleep(delay)
            delay = min(delay * 2, 60)
            retries += 1


def or_bool(a, b):
    """OR two tri-state booleans: True wins; None stays None unless one side is True."""
    if a is True or b is True:
        return True
    if a is False and b is False:
        return False
    return None


def merge_into(existing, incoming):
    existing["do_not_contact"] = or_bool(existing["do_not_contact"], incoming["do_not_contact"])
    existing["is_competitor"] = or_bool(existing["is_competitor"], incoming["is_competitor"])


def dedupe(contacts):
    by_id = {}
    dupes = 0
    for c in contacts:
        cid = c["id"]
        if cid in by_id:
            merge_into(by_id[cid], c)
            dupes += 1
        else:
            by_id[cid] = c

    by_email = {}
    for c in by_id.values():
        raw_email = c.get("email") or ""
        email_key = raw_email.strip().lower() if raw_email.strip() else None
        if email_key and email_key in by_email:
            merge_into(by_email[email_key], c)
            dupes += 1
        elif email_key:
            by_email[email_key] = c
        else:
            by_email[f"__id_{c['id']}"] = c

    return list(by_email.values()), dupes


def ingest():
    all_contacts = []
    cursor = None
    pages = 0
    total_retries = 0

    print("Starting CRM ingest...")
    while True:
        data, retries = fetch_page(cursor)
        total_retries += retries
        pages += 1

        for c in data.get("contacts", []):
            cid = c.get("id")
            if not cid:
                all_contacts.append({"_quarantine": True, "_raw": c, "_reason": "missing id"})
                continue
            raw_stage = c.get("account_stage")
            all_contacts.append({
                "id": cid,
                "name": c.get("name"),
                "company": c.get("company"),
                "title": c.get("title"),
                "account_stage": raw_stage.strip().lower() if isinstance(raw_stage, str) else raw_stage,
                "email": c.get("email"),
                "do_not_contact": normalize_bool(c.get("do_not_contact")),
                "is_competitor": normalize_bool(c.get("is_competitor")),
            })

        print(f"  Page {pages}: {len(data.get('contacts', []))} contacts, {retries} retries")
        cursor = data.get("next_cursor")
        if not cursor:
            break

    quarantined_no_id = [c for c in all_contacts if c.get("_quarantine")]
    to_dedupe = [c for c in all_contacts if not c.get("_quarantine")]

    deduped, dupes_dropped = dedupe(to_dedupe)
    good = deduped
    quarantined = len(quarantined_no_id)

    con = sqlite3.connect(DB_PATH)
    try:
        with con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS contacts (
                    id TEXT PRIMARY KEY,
                    name TEXT,
                    company TEXT,
                    title TEXT,
                    account_stage TEXT,
                    email TEXT,
                    do_not_contact INTEGER,
                    is_competitor INTEGER
                )
            """)
            con.execute("DROP TABLE IF EXISTS contacts_staging")
            con.execute("""
                CREATE TABLE contacts_staging (
                    id TEXT PRIMARY KEY,
                    name TEXT,
                    company TEXT,
                    title TEXT,
                    account_stage TEXT,
                    email TEXT,
                    do_not_contact INTEGER,
                    is_competitor INTEGER
                )
            """)

            def bool_to_int(v):
                if v is True:
                    return 1
                if v is False:
                    return 0
                return None

            con.executemany(
                """INSERT OR REPLACE INTO contacts_staging
                   (id, name, company, title, account_stage, email, do_not_contact, is_competitor)
                   VALUES (:id, :name, :company, :title, :account_stage, :email,
                           :do_not_contact, :is_competitor)""",
                [
                    {**c,
                     "do_not_contact": bool_to_int(c["do_not_contact"]),
                     "is_competitor": bool_to_int(c["is_competitor"])}
                    for c in good
                ],
            )

            con.execute("DROP TABLE IF EXISTS contacts")
            con.execute("ALTER TABLE contacts_staging RENAME TO contacts")

            con.execute("DROP TABLE IF EXISTS contacts_quarantine_staging")
            con.execute("""
                CREATE TABLE contacts_quarantine_staging (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    raw_json TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    ingested_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
            """)
            con.executemany(
                "INSERT INTO contacts_quarantine_staging (raw_json, reason) VALUES (?, ?)",
                [(json.dumps(q["_raw"]), q["_reason"]) for q in quarantined_no_id],
            )
            con.execute("DROP TABLE IF EXISTS contacts_quarantine")
            con.execute("ALTER TABLE contacts_quarantine_staging RENAME TO contacts_quarantine")

    finally:
        con.close()

    print(
        f"\nSummary: pages={pages}, retries={total_retries}, "
        f"duplicates_dropped={dupes_dropped}, rows_quarantined={quarantined}"
    )


if __name__ == "__main__":
    ingest()
