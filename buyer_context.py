"""Campaign-scoped SQLite buyer context store for the Fred again.. Reddit campaign."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import unquote, urlparse

SELLER_ACCOUNT = "ChimeraElixir"
SELLER_ACCOUNT_LOWER = SELLER_ACCOUNT.lower()

USERNAME_RE = re.compile(r"^[A-Za-z0-9_-]{3,24}$")
CONTROL_STATES = ("bot_active", "awaiting_buyer", "needs_owner", "human_owned", "closed")
HOLD_STATES = {"needs_owner", "human_owned", "closed"}
ALLOWED_HOSTS = {
    "chat.reddit.com",
    "www.reddit.com",
    "reddit.com",
    "old.reddit.com",
    "new.reddit.com",
}
FORBIDDEN_PATH_PREFIXES = (
    "/login",
    "/register",
    "/account",
    "/settings",
    "/prefs",
    "/password",
    "/api/",
    "/payments",
    "/checkout",
    "/oauth",
)

TOP_LEVEL_BUYER_SECTIONS = (
    "handled_messages",
    "response_intents",
    "public_response_intents",
    "observed_existing_public_replies",
    "leads",
    "discovery_pending_clarifications",
    "owner_escalations",
    "ambiguous_requests",
    "pending_deals",
)

OWNER_RELEASE_NOTE = (
    "Explicit holds require authorized parent/owner action; "
    "this local store does not enforce remote Reddit or Telegram permissions."
)

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS buyers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_username TEXT NOT NULL UNIQUE,
    display_username TEXT NOT NULL,
    control_state TEXT NOT NULL DEFAULT 'awaiting_buyer',
    control_reason TEXT NOT NULL DEFAULT '',
    control_source TEXT NOT NULL DEFAULT 'imported',
    control_updated_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS buyer_spellings (
    buyer_id INTEGER NOT NULL REFERENCES buyers(id) ON DELETE CASCADE,
    exact_username TEXT NOT NULL,
    PRIMARY KEY (buyer_id, exact_username)
);

CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    buyer_id INTEGER NOT NULL REFERENCES buyers(id) ON DELETE CASCADE,
    source_kind TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    target_id TEXT NOT NULL DEFAULT '',
    provenance TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    UNIQUE (buyer_id, source_kind, url, target_id)
);

CREATE TABLE IF NOT EXISTS source_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    buyer_id INTEGER NOT NULL REFERENCES buyers(id) ON DELETE CASCADE,
    section TEXT NOT NULL,
    provenance TEXT NOT NULL,
    record_kind TEXT NOT NULL,
    truth_status TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    UNIQUE (buyer_id, provenance, payload_hash)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    buyer_id INTEGER NOT NULL REFERENCES buyers(id) ON DELETE CASCADE,
    event_id TEXT NOT NULL UNIQUE,
    direction TEXT NOT NULL,
    author TEXT NOT NULL,
    author_origin TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    observed_at TEXT NOT NULL DEFAULT '',
    truth_status TEXT NOT NULL,
    provenance TEXT NOT NULL,
    raw_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    buyer_id INTEGER NOT NULL REFERENCES buyers(id) ON DELETE CASCADE,
    fact_key TEXT NOT NULL,
    fact_value TEXT NOT NULL,
    truth_status TEXT NOT NULL,
    provenance TEXT NOT NULL,
    observed_at TEXT NOT NULL DEFAULT '',
    UNIQUE (buyer_id, fact_key, fact_value, provenance)
);

CREATE TABLE IF NOT EXISTS pending_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    buyer_id INTEGER NOT NULL REFERENCES buyers(id) ON DELETE CASCADE,
    item_kind TEXT NOT NULL,
    item_key TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    provenance TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    UNIQUE (buyer_id, item_kind, item_key)
);
"""


class BuyerContextError(ValueError):
    """Raised when input validation or state invariants fail closed."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_username(username: Any, *, allow_seller: bool = False) -> str:
    if not isinstance(username, str) or not username:
        raise BuyerContextError("Username must be a non-empty string.")
    if not USERNAME_RE.fullmatch(username):
        raise BuyerContextError(f"Invalid Reddit username: {username!r}")
    if not allow_seller and username.lower() == SELLER_ACCOUNT_LOWER:
        raise BuyerContextError("Seller account cannot be stored as a buyer.")
    return username


def validate_reddit_url(url: Any) -> str:
    if not isinstance(url, str) or not url.strip():
        raise BuyerContextError("URL must be a non-empty string.")
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise BuyerContextError(f"Unsupported URL scheme: {url!r}")
    if parsed.username or parsed.password:
        raise BuyerContextError(f"URL must not contain userinfo: {url!r}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise BuyerContextError(f"Unsupported Reddit URL host: {url!r}")
    path = parsed.path or ""
    decoded = path
    while True:
        if "\\" in decoded or any(segment in {".", ".."} for segment in decoded.split("/")):
            raise BuyerContextError(f"Unsafe Reddit URL path: {url!r}")
        next_decoded = unquote(decoded)
        if next_decoded == decoded:
            break
        if next_decoded.count("/") != decoded.count("/"):
            raise BuyerContextError(f"Encoded path separator: {url!r}")
        decoded = next_decoded
    lower_path = path.lower()
    if any(lower_path.startswith(prefix) for prefix in FORBIDDEN_PATH_PREFIXES):
        raise BuyerContextError(f"Disallowed Reddit auth/account path: {url!r}")
    if host == "chat.reddit.com":
        if not path.startswith("/room/") or len(path) <= len("/room/"):
            raise BuyerContextError(f"Invalid chat.reddit.com room URL: {url!r}")
        return url
    if path.startswith("/chat/room/") and len(path) > len("/chat/room/"):
        return url
    if re.match(r"^/r/[A-Za-z0-9_]{2,32}/comments/[A-Za-z0-9]+(/|$)", path):
        return url
    raise BuyerContextError(f"Unsupported Reddit URL path: {url!r}")


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def payload_sha256(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


@contextmanager
def open_db(db_path: Path, *, allow_create: bool = False) -> Iterator[sqlite3.Connection]:
    """Open an initialized store; only owner-authorized sync may bootstrap one."""
    try:
        if allow_create:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path), isolation_level=None)
        else:
            conn = sqlite3.connect(db_path.absolute().as_uri() + "?mode=rw", uri=True, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            if allow_create:
                conn.executescript(SCHEMA_SQL)
            else:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                if not {"buyers", "buyer_spellings", "sources", "source_records", "events", "facts", "pending_items"} <= tables:
                    raise BuyerContextError("Buyer context database is not initialized.")
                conn.execute("SELECT id, canonical_username, display_username, control_state, control_reason, control_source, control_updated_at, created_at, updated_at FROM buyers LIMIT 0")
                conn.execute("PRAGMA foreign_keys = ON")
            yield conn
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        raise BuyerContextError(f"Cannot access buyer context database: {exc}") from exc


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _ensure_buyer(
    conn: sqlite3.Connection,
    username: str,
    now_iso: str,
) -> tuple[int, bool]:
    canonical = username.lower()
    row = conn.execute(
        "SELECT id FROM buyers WHERE canonical_username = ?",
        (canonical,),
    ).fetchone()
    created = False
    if row is None:
        cur = conn.execute(
            """
            INSERT INTO buyers (
                canonical_username, display_username, control_state,
                control_reason, control_source, control_updated_at,
                created_at, updated_at
            ) VALUES (?, ?, 'awaiting_buyer', '', 'imported', ?, ?, ?)
            """,
            (canonical, username, now_iso, now_iso, now_iso),
        )
        buyer_id = int(cur.lastrowid)
        created = True
    else:
        buyer_id = int(row["id"])
        conn.execute(
            "UPDATE buyers SET updated_at = ? WHERE id = ?",
            (now_iso, buyer_id),
        )
    conn.execute(
        "INSERT OR IGNORE INTO buyer_spellings (buyer_id, exact_username) VALUES (?, ?)",
        (buyer_id, username),
    )
    return buyer_id, created


def _insert_source(
    conn: sqlite3.Connection,
    buyer_id: int,
    source_kind: str,
    url: str,
    target_id: str,
    provenance: str,
    now_iso: str,
) -> int:
    if not url and not target_id:
        return 0
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO sources (
            buyer_id, source_kind, url, target_id, provenance, first_seen_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (buyer_id, source_kind, url, target_id, provenance, now_iso),
    )
    return cur.rowcount


def _insert_source_record(
    conn: sqlite3.Connection,
    buyer_id: int,
    section: str,
    provenance: str,
    record_kind: str,
    truth_status: str,
    observed_at: str,
    payload: Any,
) -> int:
    p_hash = payload_sha256(payload)
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO source_records (
            buyer_id, section, provenance, record_kind,
            truth_status, observed_at, payload_hash, raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            buyer_id,
            section,
            provenance,
            record_kind,
            truth_status,
            observed_at,
            p_hash,
            json.dumps(payload, ensure_ascii=False),
        ),
    )
    return cur.rowcount


def _insert_fact(
    conn: sqlite3.Connection,
    buyer_id: int,
    fact_key: str,
    fact_value: str,
    truth_status: str,
    provenance: str,
    observed_at: str,
) -> int:
    if not fact_value:
        return 0
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO facts (
            buyer_id, fact_key, fact_value, truth_status, provenance, observed_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (buyer_id, fact_key, fact_value, truth_status, provenance, observed_at),
    )
    return cur.rowcount


def _upsert_or_verify_event(
    conn: sqlite3.Connection,
    *,
    buyer_id: int,
    event_id: str,
    direction: str,
    author: str,
    author_origin: str,
    text: str,
    observed_at: str,
    truth_status: str,
    provenance: str,
    payload: Any,
) -> int:
    buyer = conn.execute("SELECT canonical_username FROM buyers WHERE id = ?", (buyer_id,)).fetchone()
    coherent = bool(buyer) and (
        (direction == "incoming" and author.lower() == buyer[0] and author_origin == "buyer") or
        (direction == "outgoing" and author.lower() == SELLER_ACCOUNT_LOWER and author_origin in {"seller_agent", "seller_manual", "seller_unspecified"})
    )
    if truth_status == "historical_imported" and isinstance(payload, dict):
        for key in ("direction", "message_direction"):
            if payload.get(key) is not None and str(payload[key]).strip().lower() != direction:
                coherent = False
        for key in ("author", "verified_author", "verified_sender"):
            if payload.get(key) is not None and str(payload[key]).strip().lower() != author.lower():
                coherent = False
        for key in ("author_origin", "origin"):
            if payload.get(key) is not None:
                declared = str(payload[key]).strip().lower()
                if (direction == "incoming" and declared != "buyer") or (direction == "outgoing" and declared not in {"seller_agent", "seller_manual", "seller_unspecified"}):
                    coherent = False
        if not coherent:
            return 0  # Raw source evidence is retained, but not attributed.
    if not coherent:
        raise BuyerContextError("Incoherent message author, direction, or origin.")
    existing = conn.execute(
        """
        SELECT buyer_id, direction, author, author_origin
        FROM events WHERE event_id = ?
        """,
        (event_id,),
    ).fetchone()
    if existing is not None:
        if int(existing["buyer_id"]) != buyer_id:
            raise BuyerContextError(
                f"Event {event_id!r} already belongs to a different buyer."
            )
        if existing["direction"] != direction:
            raise BuyerContextError(
                f"Conflicting direction for event {event_id!r}: "
                f"{existing['direction']!r} vs {direction!r}"
            )
        if existing["author"].lower() != author.lower():
            raise BuyerContextError(
                f"Conflicting author for event {event_id!r}: "
                f"{existing['author']!r} vs {author!r}"
            )
        if (
            existing["author_origin"] != "seller_unspecified"
            and author_origin != "seller_unspecified"
            and existing["author_origin"] != author_origin
        ):
            raise BuyerContextError(
                f"Conflicting author_origin for event {event_id!r}: "
                f"{existing['author_origin']!r} vs {author_origin!r}"
            )
        return 0

    conn.execute(
        """
        INSERT INTO events (
            buyer_id, event_id, direction, author, author_origin,
            text, observed_at, truth_status, provenance, raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            buyer_id,
            event_id,
            direction,
            author,
            author_origin,
            text,
            observed_at,
            truth_status,
            provenance,
            json.dumps(payload, ensure_ascii=False),
        ),
    )
    return 1


def _insert_pending_item(
    conn: sqlite3.Connection,
    *,
    buyer_id: int,
    item_kind: str,
    item_key: str,
    status: str,
    summary: str,
    provenance: str,
    payload: Any,
) -> int:
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO pending_items (
            buyer_id, item_kind, item_key, status, summary, provenance, raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            buyer_id,
            item_kind,
            item_key,
            status,
            summary,
            provenance,
            json.dumps(payload, ensure_ascii=False),
        ),
    )
    if cur.rowcount == 0 and status in ("pending", "invalidated"):
        conn.execute(
            """
            UPDATE pending_items
            SET status = ?, summary = ?, provenance = ?, raw_json = ?
            WHERE buyer_id = ? AND item_kind = ? AND item_key = ? AND status = ?
            """,
            (status, summary, provenance, json.dumps(payload, ensure_ascii=False), buyer_id, item_kind, item_key,
             "pending" if status == "invalidated" else "invalidated"),
        )
    return cur.rowcount


def _is_escalation_invalidated(record: dict[str, Any]) -> bool:
    direction = str(record.get("message_direction") or "").strip().lower()
    verified_sender = str(record.get("verified_sender") or "").strip().lower()
    intent = str(record.get("intent") or "").strip().lower()
    status = str(record.get("status") or "").strip().lower()
    if status in {"unresolved", "pending", "open", "unknown"}:
        return False
    if direction == "outgoing" or verified_sender == SELLER_ACCOUNT_LOWER:
        return True
    return status in {"resolved", "dismissed", "superseded", "invalidated"} or bool(
        re.match(r"^invalid escalation dismissed(?:[;.!]|$)", intent)
    )


def _extract_timestamp(record: dict[str, Any]) -> str:
    for key in (
        "observed_at",
        "recorded_at",
        "verified_at",
        "outgoing_timestamp",
        "latest_observed_at",
        "timestamp",
    ):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    ts_list = record.get("timestamps_utc")
    if isinstance(ts_list, list) and ts_list and isinstance(ts_list[-1], str):
        return ts_list[-1]
    return ""


def _collect_journal_entries(data: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """Collect structured per-user records without NLP on narrative strings."""
    entries: list[dict[str, Any]] = []
    skipped_without_username = 0

    for section in TOP_LEVEL_BUYER_SECTIONS:
        items = data.get(section)
        if items is None:
            continue
        if not isinstance(items, list):
            raise BuyerContextError(f"Expected list for section {section!r}.")
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                raise BuyerContextError(f"Expected dict at $.{section}[{idx}].")
            if "username" not in item:
                skipped_without_username += 1
                continue
            username = validate_username(item["username"])
            entries.append(
                {
                    "username": username,
                    "section": section,
                    "provenance": f"$.{section}[{idx}]",
                    "payload": item,
                }
            )

    coverage = data.get("coverage")
    if isinstance(coverage, dict):
        priority_inbox = coverage.get("priority_inbox")
        if isinstance(priority_inbox, dict):
            histories = priority_inbox.get("buyer_histories")
            if isinstance(histories, list):
                for idx, item in enumerate(histories):
                    if isinstance(item, dict) and "username" in item:
                        username = validate_username(item["username"])
                        entries.append(
                            {
                                "username": username,
                                "section": "coverage.priority_inbox.buyer_histories",
                                "provenance": f"$.coverage.priority_inbox.buyer_histories[{idx}]",
                                "payload": item,
                            }
                        )
        decisions = coverage.get("scheduled_candidate_decisions")
        if isinstance(decisions, list):
            for idx, item in enumerate(decisions):
                if not isinstance(item, dict):
                    continue
                if "username" not in item:
                    skipped_without_username += 1
                    continue
                username = validate_username(item["username"])
                entries.append(
                    {
                        "username": username,
                        "section": "coverage.scheduled_candidate_decisions",
                        "provenance": f"$.coverage.scheduled_candidate_decisions[{idx}]",
                        "payload": item,
                    }
                )

    def walk_check(obj: Any, path: str, section_name: str) -> None:
        nonlocal skipped_without_username
        if isinstance(obj, dict):
            if "username" in obj:
                username = validate_username(obj["username"])
                entries.append(
                    {
                        "username": username,
                        "section": section_name,
                        "provenance": path,
                        "payload": obj,
                    }
                )
                return
            for key, val in obj.items():
                if key in ("chat", "requests") and isinstance(val, dict):
                    for subkey, subval in val.items():
                        if isinstance(subval, dict) and USERNAME_RE.fullmatch(subkey):
                            if subkey.lower() == SELLER_ACCOUNT_LOWER:
                                continue
                            entries.append(
                                {
                                    "username": subkey,
                                    "section": section_name,
                                    "provenance": f"{path}.{key}.{subkey}",
                                    "payload": subval,
                                }
                            )
                    continue
                if isinstance(val, dict) and any(
                    k in val for k in ("target_id", "conversation_url", "reply_url")
                ) and "username" not in val and not any(
                    isinstance(sv, dict) and "username" in sv for sv in val.values()
                ):
                    skipped_without_username += 1
                    continue
                walk_check(val, f"{path}.{key}", section_name)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                walk_check(item, f"{path}[{idx}]", section_name)

    for key, val in data.items():
        if key.startswith(("check_", "latest_partial_check_")) and isinstance(val, dict):
            walk_check(val, f"$.{key}", key)

    covered = {entry["provenance"]: entry["username"] for entry in entries}

    def walk_nested(obj: Any, path: str, section: str, parent: str | None = None) -> None:
        if isinstance(obj, dict):
            username = validate_username(obj["username"]) if "username" in obj else None
            if username and ((parent and username.lower() != parent.lower()) or (path in covered and username.lower() != covered[path].lower())):
                raise BuyerContextError(f"Conflicting nested usernames at {path}")
            if username and path not in covered and not parent:
                entries.append({"username": username, "section": section, "provenance": path, "payload": obj})
                covered[path] = username
            for key, value in obj.items():
                if isinstance(value, (dict, list)):
                    walk_nested(value, f"{path}.{key}", section, username or parent)
        elif isinstance(obj, list):
            for idx, value in enumerate(obj):
                walk_nested(value, f"{path}[{idx}]", section, None)

    for key, value in data.items():
        walk_nested(value, f"$.{key}", key)

    return entries, skipped_without_username


def _ingest_entry(
    conn: sqlite3.Connection,
    entry: dict[str, Any],
    now_iso: str,
) -> dict[str, int]:
    username: str = entry["username"]
    section: str = entry["section"]
    provenance: str = entry["provenance"]
    payload: dict[str, Any] = entry["payload"]

    buyer_id, created = _ensure_buyer(conn, username, now_iso)
    counts = {
        "buyers_added": 1 if created else 0,
        "sources_added": 0,
        "records_added": 0,
        "events_added": 0,
    }

    observed_at = _extract_timestamp(payload)
    counts["records_added"] += _insert_source_record(
        conn,
        buyer_id=buyer_id,
        section=section,
        provenance=provenance,
        record_kind=section,
        truth_status="historical_imported",
        observed_at=observed_at,
        payload=payload,
    )

    conv_url = payload.get("conversation_url")
    if isinstance(conv_url, str) and conv_url.strip():
        counts["sources_added"] += _insert_source(
            conn, buyer_id, "dm_room", conv_url.strip(), "", provenance, now_iso
        )

    target_id = ""
    for tid_key in ("target_id", "target", "thingid"):
        if isinstance(payload.get(tid_key), str) and payload[tid_key].strip():
            target_id = payload[tid_key].strip()
            break

    pub_url = payload.get("url")
    if isinstance(pub_url, str) and pub_url.strip():
        counts["sources_added"] += _insert_source(
            conn, buyer_id, "public_target", pub_url.strip(), target_id, provenance, now_iso
        )
    elif target_id:
        counts["sources_added"] += _insert_source(
            conn, buyer_id, "public_target", "", target_id, provenance, now_iso
        )

    reply_id = payload.get("reply_id") if isinstance(payload.get("reply_id"), str) else ""
    reply_url = payload.get("reply_url") if isinstance(payload.get("reply_url"), str) else ""
    if reply_url.strip() or reply_id.strip():
        counts["sources_added"] += _insert_source(
            conn,
            buyer_id,
            "public_reply",
            reply_url.strip(),
            reply_id.strip(),
            provenance,
            now_iso,
        )

    for fact_key in ("city", "date", "category", "quantity", "disposition", "decision"):
        val = payload.get(fact_key)
        if val is not None and str(val).strip():
            _insert_fact(
                conn,
                buyer_id,
                fact_key,
                str(val).strip(),
                "historical_imported",
                provenance,
                observed_at,
            )

    if section == "leads" and isinstance(payload.get("status"), str) and payload["status"].strip():
        _insert_fact(
            conn,
            buyer_id,
            "lead_status",
            payload["status"].strip(),
            "historical_imported",
            provenance,
            observed_at,
        )

    if section == "handled_messages" and isinstance(payload.get("event_id"), str) and payload["event_id"].strip():
        counts["events_added"] += _upsert_or_verify_event(
            conn,
            buyer_id=buyer_id,
            event_id=payload["event_id"].strip(),
            direction="incoming",
            author=username,
            author_origin="buyer",
            text=str(payload.get("text") or ""),
            observed_at=observed_at,
            truth_status="historical_imported",
            provenance=provenance,
            payload=payload,
        )

    live_recs = payload.get("live_message_records")
    if isinstance(live_recs, list):
        for r_idx, rec in enumerate(live_recs):
            if not isinstance(rec, dict):
                continue
            eid = rec.get("event_id")
            if not isinstance(eid, str) or not eid.strip():
                continue
            label = str(rec.get("label") or "").strip()
            label_author = label.split(" said", 1)[0].lower() if " said" in label else ""
            if label_author == SELLER_ACCOUNT_LOWER:
                direction, author, origin = "outgoing", SELLER_ACCOUNT, "seller_unspecified"
            elif label_author == username.lower():
                direction, author, origin = "incoming", username, "buyer"
            else:
                # Retain ambiguous messages in raw evidence, not attributed events.
                continue
            counts["events_added"] += _upsert_or_verify_event(
                conn,
                buyer_id=buyer_id,
                event_id=eid.strip(),
                direction=direction,
                author=author,
                author_origin=origin,
                text=str(rec.get("text") or ""),
                observed_at=str(rec.get("time") or observed_at),
                truth_status="historical_imported",
                provenance=f"{provenance}.live_message_records[{r_idx}]",
                payload=rec,
            )

    if reply_id.strip():
        verified_author = str(payload.get("verified_author") or SELLER_ACCOUNT).strip()
        origin = "seller_unspecified"
        counts["events_added"] += _upsert_or_verify_event(
            conn,
            buyer_id=buyer_id,
            event_id=reply_id.strip(),
            direction="outgoing",
            author=verified_author,
            author_origin=origin,
            text=str(payload.get("text") or ""),
            observed_at=observed_at,
            truth_status="historical_imported",
            provenance=provenance,
            payload=payload,
        )

    for eid_key in ("outgoing_event_id", "request_event_id"):
        eid = payload.get(eid_key)
        if isinstance(eid, str) and eid.strip():
            if eid_key == "outgoing_event_id":
                direction, author, origin = (
                    "outgoing",
                    str(payload.get("verified_author") or SELLER_ACCOUNT).strip(),
                    "seller_unspecified",
                )
            else:
                direction = str(payload.get("direction") or "incoming").strip().lower()
                author = str(payload.get("verified_author") or username).strip()
                origin = "buyer" if direction == "incoming" else "seller_unspecified"
            counts["events_added"] += _upsert_or_verify_event(
                conn,
                buyer_id=buyer_id,
                event_id=eid.strip(),
                direction=direction,
                author=author,
                author_origin=origin,
                text=str(payload.get("text") or ""),
                observed_at=observed_at,
                truth_status="historical_imported",
                provenance=provenance,
                payload=payload,
            )

    if section == "discovery_pending_clarifications":
        clar_key = target_id or provenance
        # Legacy rows were keyed "<key>:<payload hash>"; retire them (substr, not LIKE: '_' is a wildcard).
        conn.execute(
            "UPDATE pending_items SET status = 'invalidated' WHERE buyer_id = ? AND item_kind = 'clarification'"
            " AND status = 'pending' AND substr(item_key, 1, ?) = ?",
            (buyer_id, len(clar_key) + 1, clar_key + ":"),
        )
        _insert_pending_item(
            conn,
            buyer_id=buyer_id,
            item_kind="clarification",
            item_key=clar_key,
            status="invalidated" if _is_escalation_invalidated(payload) else "pending",
            summary=str(payload.get("reason") or ""),
            provenance=provenance,
            payload=payload,
        )

    if section == "owner_escalations":
        invalidated = _is_escalation_invalidated(payload)
        esc_status = "invalidated" if invalidated else "pending"
        item_key = str(
            payload.get("telegram_message_id")
            or payload.get("escalation_id")
            or payload.get("source_event_id")
            or payload.get("event_id")
            or payload.get("request_event_id")
            or (payload["incoming_event_ids"][0] if isinstance(payload.get("incoming_event_ids"), list) and payload["incoming_event_ids"] else None)
            or payload_sha256(payload)[:16]
        )
        _insert_pending_item(
            conn,
            buyer_id=buyer_id,
            item_kind="owner_escalation",
            item_key=item_key,
            status=esc_status,
            summary=str(payload.get("question") or payload.get("intent") or ""),
            provenance=provenance,
            payload=payload,
        )
        if not invalidated and isinstance(payload.get("incoming_event_ids"), list):
            ts_list = payload.get("timestamps_utc") or []
            for e_idx, eid in enumerate(payload["incoming_event_ids"]):
                if not isinstance(eid, str) or not eid.strip():
                    continue
                ts_val = ts_list[e_idx] if e_idx < len(ts_list) and isinstance(ts_list[e_idx], str) else observed_at
                counts["events_added"] += _upsert_or_verify_event(
                    conn,
                    buyer_id=buyer_id,
                    event_id=eid.strip(),
                    direction="incoming",
                    author=str(payload.get("verified_sender") or username).strip(),
                    author_origin="buyer",
                    text=str(payload.get("question") or ""),
                    observed_at=ts_val,
                    truth_status="historical_imported",
                    provenance=f"{provenance}.incoming_event_ids[{e_idx}]",
                    payload=payload,
                )

    return counts


def _refresh_imported_control_states(conn: sqlite3.Connection, now_iso: str) -> None:
    """Update control state ONLY for imported-control buyers; never override manual holds."""
    rows = conn.execute(
        "SELECT id, control_state, control_source FROM buyers"
    ).fetchall()
    for row in rows:
        if row["control_source"] == "manual_control" or row["control_state"] in HOLD_STATES:
            continue
        buyer_id = int(row["id"])
        pending_esc = conn.execute(
            """
            SELECT summary FROM pending_items
            WHERE buyer_id = ? AND item_kind = 'owner_escalation' AND status = 'pending'
            ORDER BY id DESC LIMIT 1
            """,
            (buyer_id,),
        ).fetchone()
        if pending_esc is not None:
            conn.execute(
                """
                UPDATE buyers
                SET control_state = 'needs_owner',
                    control_reason = ?,
                    control_updated_at = ?
                WHERE id = ?
                """,
                (str(pending_esc["summary"]) or "Pending owner escalation", now_iso, buyer_id),
            )


def cmd_sync(db_path: Path, journal_path: Path, *, allow_create: bool = True) -> dict[str, Any]:
    try:
        raw_text = journal_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BuyerContextError(f"Failed to read/parse journal: {exc}") from exc

    if not isinstance(data, dict):
        raise BuyerContextError("Journal root must be a JSON object.")

    entries, skipped_without_username = _collect_journal_entries(data)
    now_iso = utc_now_iso()

    buyers_added = 0
    sources_added = 0
    records_added = 0
    events_added = 0

    with open_db(db_path, allow_create=allow_create) as conn:
        with write_transaction(conn):
            for entry in entries:
                delta = _ingest_entry(conn, entry, now_iso)
                buyers_added += delta["buyers_added"]
                sources_added += delta["sources_added"]
                records_added += delta["records_added"]
                events_added += delta["events_added"]
            _refresh_imported_control_states(conn, now_iso)

        totals = {
            "buyers_total": conn.execute("SELECT COUNT(*) FROM buyers").fetchone()[0],
            "sources_total": conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0],
            "records_total": conn.execute("SELECT COUNT(*) FROM source_records").fetchone()[0],
            "events_total": conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            "facts_total": conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0],
            "pending_items_total": conn.execute(
                "SELECT COUNT(*) FROM pending_items WHERE status = 'pending'"
            ).fetchone()[0],
        }

    return {
        "ok": True,
        "journal_path": str(journal_path),
        "buyers_added": buyers_added,
        "sources_added": sources_added,
        "records_added": records_added,
        "events_added": events_added,
        "skipped_without_username": skipped_without_username,
        **totals,
    }


def cmd_show(db_path: Path, username: str) -> dict[str, Any]:
    validated = validate_username(username)
    canonical = validated.lower()
    with open_db(db_path) as conn:
        buyer = conn.execute(
            "SELECT * FROM buyers WHERE canonical_username = ?",
            (canonical,),
        ).fetchone()
        if buyer is None:
            raise BuyerContextError(f"Buyer not found: {validated}")
        buyer_id = int(buyer["id"])

        spellings = [
            r["exact_username"]
            for r in conn.execute(
                "SELECT exact_username FROM buyer_spellings WHERE buyer_id = ? ORDER BY exact_username",
                (buyer_id,),
            ).fetchall()
        ]
        source_rows = conn.execute(
            "SELECT source_kind, url, target_id, provenance, first_seen_at FROM sources WHERE buyer_id = ? ORDER BY id",
            (buyer_id,),
        ).fetchall()
        sources = {"dm_rooms": [], "public_targets": [], "public_replies": []}
        kind_map = {
            "dm_room": "dm_rooms",
            "public_target": "public_targets",
            "public_reply": "public_replies",
        }
        for s in source_rows:
            bucket = kind_map.get(s["source_kind"], "public_targets")
            sources[bucket].append(
                {
                    "url": s["url"],
                    "target_id": s["target_id"],
                    "provenance": s["provenance"],
                    "first_seen_at": s["first_seen_at"],
                }
            )

        fact_rows = conn.execute(
            "SELECT fact_key, fact_value, truth_status, provenance, observed_at FROM facts WHERE buyer_id = ? ORDER BY id",
            (buyer_id,),
        ).fetchall()
        facts: dict[str, list[dict[str, Any]]] = {}
        distinct_by_key: dict[str, set[str]] = {}
        for f in fact_rows:
            facts.setdefault(f["fact_key"], []).append(
                {
                    "value": f["fact_value"],
                    "truth_status": f["truth_status"],
                    "provenance": f["provenance"],
                    "observed_at": f["observed_at"],
                }
            )
            distinct_by_key.setdefault(f["fact_key"], set()).add(f["fact_value"])

        fact_contradictions = [
            {"fact_key": key, "values": facts[key]}
            for key, vals in distinct_by_key.items()
            if len(vals) > 1
        ]

        pending_rows = conn.execute(
            "SELECT item_kind, item_key, status, summary, provenance, raw_json FROM pending_items WHERE buyer_id = ? ORDER BY id",
            (buyer_id,),
        ).fetchall()
        pending_items = []
        historical_items = []
        for p in pending_rows:
            item_dict = {
                "item_kind": p["item_kind"],
                "item_key": p["item_key"],
                "status": p["status"],
                "summary": p["summary"],
                "provenance": p["provenance"],
                "raw": json.loads(p["raw_json"]),
            }
            if p["status"] == "pending":
                pending_items.append(item_dict)
            else:
                historical_items.append(item_dict)

        event_rows = conn.execute(
            """
            SELECT event_id, direction, author, author_origin, text,
                   observed_at, truth_status, provenance
            FROM events WHERE buyer_id = ? ORDER BY id
            """,
            (buyer_id,),
        ).fetchall()
        events = [dict(e) for e in event_rows]

        rec_rows = conn.execute(
            """
            SELECT section, provenance, record_kind, truth_status, observed_at, raw_json
            FROM source_records WHERE buyer_id = ? ORDER BY id
            """,
            (buyer_id,),
        ).fetchall()
        source_records = [
            {
                "section": r["section"],
                "provenance": r["provenance"],
                "record_kind": r["record_kind"],
                "truth_status": r["truth_status"],
                "observed_at": r["observed_at"],
                "payload": json.loads(r["raw_json"]),
            }
            for r in rec_rows
        ]

        has_pending_escalation = any(
            p["item_kind"] == "owner_escalation" for p in pending_items
        )
        hold_active = buyer["control_state"] in ("needs_owner", "human_owned") or has_pending_escalation
        automation_allowed = buyer["control_state"] in ("bot_active", "awaiting_buyer") and not hold_active
        return {
            "ok": True,
            "buyer": {
                "canonical_username": buyer["canonical_username"],
                "display_username": buyer["display_username"],
                "observed_spellings": spellings,
            },
            "control": {
                "state": buyer["control_state"],
                "reason": buyer["control_reason"],
                "source": buyer["control_source"],
                "hold_active": hold_active,
                "automation_allowed": automation_allowed,
                "updated_at": buyer["control_updated_at"],
                "owner_release_note": OWNER_RELEASE_NOTE,
            },
            "sources": sources,
            "facts": facts,
            "fact_contradictions": fact_contradictions,
            "pending_items": pending_items,
            "historical_items": historical_items,
            "events": events,
            "source_records": source_records,
        }


def cmd_list(db_path: Path) -> dict[str, Any]:
    with open_db(db_path) as conn:
        buyer_rows = conn.execute(
            "SELECT * FROM buyers ORDER BY canonical_username"
        ).fetchall()
        buyers = []
        actionable_holds = []
        for b in buyer_rows:
            bid = int(b["id"])
            dm_count = conn.execute(
                "SELECT COUNT(*) FROM sources WHERE buyer_id = ? AND source_kind = 'dm_room'",
                (bid,),
            ).fetchone()[0]
            pub_target_count = conn.execute(
                "SELECT COUNT(*) FROM sources WHERE buyer_id = ? AND source_kind = 'public_target'",
                (bid,),
            ).fetchone()[0]
            pub_reply_count = conn.execute(
                "SELECT COUNT(*) FROM sources WHERE buyer_id = ? AND source_kind = 'public_reply'",
                (bid,),
            ).fetchone()[0]
            pending_escalation_count = conn.execute(
                "SELECT COUNT(*) FROM pending_items WHERE buyer_id = ? AND item_kind = 'owner_escalation' AND status = 'pending'",
                (bid,),
            ).fetchone()[0]
            pending_clarification_count = conn.execute(
                "SELECT COUNT(*) FROM pending_items WHERE buyer_id = ? AND item_kind = 'clarification' AND status = 'pending'",
                (bid,),
            ).fetchone()[0]
            event_count = conn.execute(
                "SELECT COUNT(*) FROM events WHERE buyer_id = ?",
                (bid,),
            ).fetchone()[0]
            hold_active = b["control_state"] in ("needs_owner", "human_owned") or pending_escalation_count > 0
            automation_allowed = b["control_state"] in ("bot_active", "awaiting_buyer") and not hold_active
            summary = {
                "canonical_username": b["canonical_username"],
                "display_username": b["display_username"],
                "control_state": b["control_state"],
                "control_reason": b["control_reason"],
                "control_source": b["control_source"],
                "hold_active": hold_active,
                "automation_allowed": automation_allowed,
                "dm_room_count": dm_count,
                "public_target_count": pub_target_count,
                "public_reply_count": pub_reply_count,
                "pending_escalation_count": pending_escalation_count,
                "pending_clarification_count": pending_clarification_count,
                "event_count": event_count,
            }
            buyers.append(summary)
            if hold_active:
                actionable_holds.append(
                    {
                        "canonical_username": b["canonical_username"],
                        "display_username": b["display_username"],
                        "control_state": b["control_state"],
                        "control_reason": b["control_reason"],
                        "pending_escalation_count": pending_escalation_count,
                    }
                )
        return {
            "ok": True,
            "buyer_count": len(buyers),
            "actionable_hold_count": len(actionable_holds),
            "buyers": buyers,
            "actionable_holds": actionable_holds,
        }


def cmd_control(db_path: Path, username: str, state: str, reason: str) -> dict[str, Any]:
    validated = validate_username(username)
    if state not in CONTROL_STATES:
        raise BuyerContextError(f"Unsupported control state: {state!r}")
    clean_reason = reason.strip()
    if not clean_reason:
        raise BuyerContextError("Control reason must be non-empty.")
    now_iso = utc_now_iso()
    canonical = validated.lower()
    with open_db(db_path) as conn:
        with write_transaction(conn):
            row = conn.execute(
                "SELECT id FROM buyers WHERE canonical_username = ?",
                (canonical,),
            ).fetchone()
            if row is None:
                raise BuyerContextError(f"Buyer not found: {validated}")
            conn.execute(
                """
                UPDATE buyers
                SET control_state = ?,
                    control_reason = ?,
                    control_source = 'manual_control',
                    control_updated_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (state, clean_reason, now_iso, now_iso, int(row["id"])),
            )
    return {
        "ok": True,
        "canonical_username": canonical,
        "state": state,
        "reason": clean_reason,
        "source": "manual_control",
        "updated_at": now_iso,
        "owner_release_note": OWNER_RELEASE_NOTE,
    }


def _validate_record_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise BuyerContextError("Observation file must contain a JSON object.")

    username = validate_username(payload.get("username"))
    event_id = payload.get("event_id") or payload.get("source_event_id") or payload.get("observation_id")
    if not isinstance(event_id, str) or not event_id.strip():
        raise BuyerContextError("Observation requires a non-empty string event_id.")
    event_id = event_id.strip()

    observed_at = payload.get("observed_at")
    if not isinstance(observed_at, str) or not observed_at.strip():
        raise BuyerContextError("Observation requires an ISO-8601 observed_at timestamp.")
    try:
        datetime.fromisoformat(observed_at.strip())
    except ValueError as exc:
        raise BuyerContextError(f"Invalid ISO-8601 observed_at: {observed_at!r}") from exc
    observed_at = observed_at.strip()

    provenance = payload.get("provenance")
    if not isinstance(provenance, str) or not provenance.strip():
        raise BuyerContextError("Observation requires a non-empty provenance string.")
    provenance = provenance.strip()

    kind = str(payload.get("kind") or "message").strip().lower()
    direction = payload.get("direction")
    author = payload.get("author")
    author_origin = payload.get("author_origin") or payload.get("origin")

    is_message = kind == "message" or direction is not None or author is not None
    if is_message:
        if not isinstance(direction, str) or direction.strip().lower() not in ("incoming", "outgoing"):
            raise BuyerContextError("Message observation requires direction 'incoming' or 'outgoing'.")
        direction = direction.strip().lower()
        if not isinstance(author, str) or not author.strip():
            raise BuyerContextError("Message observation requires an explicit author.")
        author = validate_username(author.strip(), allow_seller=True)

        if direction == "incoming":
            if author.lower() == SELLER_ACCOUNT_LOWER:
                raise BuyerContextError(
                    f"Incoherent incoming message: author cannot be {SELLER_ACCOUNT}."
                )
            if author.lower() != username.lower():
                raise BuyerContextError(
                    f"Incoherent incoming message: author {author!r} does not match buyer {username!r}."
                )
            if author_origin is not None and str(author_origin).strip().lower() != "buyer":
                raise BuyerContextError("Incoming buyer message cannot claim seller author_origin.")
            resolved_origin = "buyer"
        else:
            if author.lower() != SELLER_ACCOUNT_LOWER:
                raise BuyerContextError(
                    f"Incoherent outgoing message: author {author!r} must be {SELLER_ACCOUNT}."
                )
            if author_origin is None:
                resolved_origin = "seller_unspecified"
            else:
                norm_origin = str(author_origin).strip().lower()
                if norm_origin not in ("seller_agent", "seller_manual", "seller_unspecified"):
                    raise BuyerContextError(f"Invalid outgoing author_origin: {author_origin!r}")
                resolved_origin = norm_origin
    else:
        direction = ""
        author = ""
        resolved_origin = ""

    urls: list[tuple[str, str, str]] = []
    target_id = str(payload.get("target_id") or "").strip()
    reply_id = str(payload.get("reply_id") or "").strip()

    if "conversation_url" in payload and payload["conversation_url"]:
        u = validate_reddit_url(payload["conversation_url"])
        urls.append(("dm_room", u, ""))
    if "url" in payload and payload["url"]:
        u = validate_reddit_url(payload["url"])
        kind_u = "dm_room" if ("/chat/room/" in u or "chat.reddit.com" in u) else "public_target"
        urls.append((kind_u, u, target_id if kind_u == "public_target" else ""))
    if "reply_url" in payload and payload["reply_url"]:
        u = validate_reddit_url(payload["reply_url"])
        urls.append(("public_reply", u, reply_id))
    if "urls" in payload and payload["urls"] is not None:
        if not isinstance(payload["urls"], list):
            raise BuyerContextError("'urls' must be a list.")
        for raw_u in payload["urls"]:
            if isinstance(raw_u, str):
                u = validate_reddit_url(raw_u)
                kind_u = "dm_room" if ("/chat/room/" in u or "chat.reddit.com" in u) else "public_target"
                urls.append((kind_u, u, ""))
            elif isinstance(raw_u, dict):
                u = validate_reddit_url(raw_u.get("url"))
                kind_u = str(raw_u.get("kind") or ("dm_room" if ("/chat/room/" in u or "chat.reddit.com" in u) else "public_target"))
                tid_u = str(raw_u.get("target_id") or "").strip()
                urls.append((kind_u, u, tid_u))
            else:
                raise BuyerContextError("Each entry in 'urls' must be a URL string or object.")

    if target_id and not any(k == "public_target" for k, _, _ in urls):
        urls.append(("public_target", "", target_id))

    facts = payload.get("facts") or {}
    if not isinstance(facts, dict):
        raise BuyerContextError("'facts' must be an object.")

    return {
        "username": username,
        "event_id": event_id,
        "observed_at": observed_at,
        "provenance": provenance,
        "is_message": is_message,
        "direction": direction,
        "author": author,
        "author_origin": resolved_origin,
        "text": str(payload.get("text") or ""),
        "urls": urls,
        "facts": {str(k): str(v) for k, v in facts.items() if v is not None and str(v).strip()},
        "raw": payload,
    }


def cmd_record(db_path: Path, file_path: Path) -> dict[str, Any]:
    try:
        raw_payload = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BuyerContextError(f"Failed to read/parse observation file: {exc}") from exc

    obs = _validate_record_payload(raw_payload)
    now_iso = utc_now_iso()
    sources_added = 0
    events_added = 0

    with open_db(db_path) as conn:
        with write_transaction(conn):
            buyer_id, created = _ensure_buyer(conn, obs["username"], now_iso)
            for s_kind, s_url, s_tid in obs["urls"]:
                sources_added += _insert_source(
                    conn, buyer_id, s_kind, s_url, s_tid, obs["provenance"], now_iso
                )
            _insert_source_record(
                conn,
                buyer_id=buyer_id,
                section="live_record",
                provenance=obs["provenance"],
                record_kind="live_observation",
                truth_status="live_observed",
                observed_at=obs["observed_at"],
                payload=obs["raw"],
            )
            for fk, fv in obs["facts"].items():
                _insert_fact(
                    conn,
                    buyer_id,
                    fk,
                    fv,
                    "live_observed",
                    obs["provenance"],
                    obs["observed_at"],
                )
            if obs["is_message"]:
                events_added += _upsert_or_verify_event(
                    conn,
                    buyer_id=buyer_id,
                    event_id=obs["event_id"],
                    direction=obs["direction"],
                    author=obs["author"],
                    author_origin=obs["author_origin"],
                    text=obs["text"],
                    observed_at=obs["observed_at"],
                    truth_status="live_observed",
                    provenance=obs["provenance"],
                    payload=obs["raw"],
                )

    return {
        "ok": True,
        "canonical_username": obs["username"].lower(),
        "event_id": obs["event_id"],
        "buyer_created": created,
        "event_added": bool(events_added),
        "deduplicated": obs["is_message"] and not bool(events_added),
        "sources_added": sources_added,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Campaign-scoped buyer context SQLite store."
    )
    parser.add_argument("--db", required=True, type=Path, help="Path to SQLite database.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="Import journal; initial database bootstrap is owner-only.")
    p_sync.add_argument("--journal", required=True, type=Path, help="Path to conversations.json.")

    p_show = sub.add_parser("show", help="Show per-buyer context view.")
    p_show.add_argument("username", help="Reddit username (matched case-insensitively).")

    sub.add_parser("list", help="List stored buyers and actionable holds.")

    p_rec = sub.add_parser("record", help="Record a structured live observation from JSON file.")
    p_rec.add_argument("--file", required=True, type=Path, help="Path to observation JSON.")

    p_ctrl = sub.add_parser("control", help="Set buyer control state and reason.")
    p_ctrl.add_argument("username", help="Reddit username.")
    p_ctrl.add_argument("--state", required=True, choices=CONTROL_STATES, help="Target state.")
    p_ctrl.add_argument("--reason", required=True, help="Explicit human/watcher reason.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "sync":
            result = cmd_sync(args.db, args.journal)
        elif args.command == "show":
            result = cmd_show(args.db, args.username)
        elif args.command == "list":
            result = cmd_list(args.db)
        elif args.command == "record":
            result = cmd_record(args.db, args.file)
        elif args.command == "control":
            result = cmd_control(args.db, args.username, args.state, args.reason)
        else:
            raise BuyerContextError(f"Unknown command: {args.command}")
    except BuyerContextError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
