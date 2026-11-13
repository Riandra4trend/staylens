"""SQLite registry: leads, contacts, media, previews, messages, suppressions, tours and the
reasoning cache.

Files on disk hold the artifacts (photos, videos, sites); SQLite holds the index, the outreach
state that must never be lost (who was contacted, who opted out) and usage accounting.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from staylens.schemas.common import utcnow
from staylens.schemas.leads import (
    Contact,
    LeadRecord,
    LeadScore,
    LeadStage,
    Listing,
    MediaRecord,
    PreviewRecord,
)
from staylens.schemas.outreach import (
    Channel,
    ComplianceDecision,
    ConsentState,
    MessageStatus,
    OutreachMessage,
)
from staylens.schemas.tour import StepStatus, TourConfig, TourRecord, TourStatus, TourStep
from staylens.schemas.usage import LLMCallRecord

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    lead_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    name TEXT NOT NULL,
    city TEXT,
    country_code TEXT,
    property_type TEXT,
    website TEXT,
    score REAL,
    tier TEXT,
    score_reasons TEXT,
    stage TEXT NOT NULL DEFAULT 'new',
    consent TEXT NOT NULL DEFAULT 'unknown',
    listing TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source, source_id)
);
CREATE INDEX IF NOT EXISTS ix_leads_stage ON leads(stage);
CREATE TABLE IF NOT EXISTS contacts (
    lead_id TEXT NOT NULL REFERENCES leads(lead_id) ON DELETE CASCADE,
    email TEXT NOT NULL,
    kind TEXT NOT NULL,
    origin TEXT NOT NULL,
    source_url TEXT,
    score INTEGER NOT NULL,
    mx_ok INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (lead_id, email)
);
CREATE TABLE IF NOT EXISTS media (
    lead_id TEXT NOT NULL REFERENCES leads(lead_id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    meta TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (lead_id, kind)
);
CREATE TABLE IF NOT EXISTS previews (
    lead_id TEXT PRIMARY KEY REFERENCES leads(lead_id) ON DELETE CASCADE,
    token TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    published_at TEXT,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id TEXT NOT NULL REFERENCES leads(lead_id) ON DELETE CASCADE,
    channel TEXT NOT NULL,
    to_address TEXT,
    subject TEXT,
    body_text TEXT NOT NULL,
    body_html TEXT,
    status TEXT NOT NULL,
    compliance TEXT,
    preview_url TEXT,
    provider_id TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    approved_at TEXT,
    sent_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_messages_lead ON messages(lead_id);
CREATE INDEX IF NOT EXISTS ix_messages_status ON messages(status);
CREATE TABLE IF NOT EXISTS suppressions (
    address TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id TEXT,
    type TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_lead ON events(lead_id);
CREATE TABLE IF NOT EXISTS tours (
    tour_id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    lead_id TEXT,
    status TEXT NOT NULL,
    config TEXT NOT NULL,
    media_root TEXT NOT NULL,
    repo TEXT,
    hostname TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    live_at TEXT
);
CREATE TABLE IF NOT EXISTS tour_steps (
    tour_id TEXT NOT NULL REFERENCES tours(tour_id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    output TEXT NOT NULL DEFAULT '{}',
    started_at TEXT,
    finished_at TEXT,
    PRIMARY KEY (tour_id, key)
);
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    lead_id TEXT,
    task TEXT NOT NULL,
    backend TEXT NOT NULL,
    model TEXT,
    prompt_chars INTEGER NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cached_input_tokens INTEGER,
    reasoning_tokens INTEGER,
    cost_usd REAL,
    duration_s REAL NOT NULL,
    cache_hit INTEGER NOT NULL,
    attempts INTEGER NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_cache (
    key TEXT PRIMARY KEY,
    backend TEXT NOT NULL,
    model TEXT,
    task TEXT NOT NULL,
    response TEXT NOT NULL,
    usage TEXT,
    created_at TEXT NOT NULL
);
"""


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def merge_listings(old: Listing, new: Listing) -> Listing:
    """Combine two reads of the same property. A later summary read must not erase what a
    detail read found: set values win over empty ones, and the longer photo list is kept."""
    merged = old.model_dump()
    for key, value in new.model_dump().items():
        if key in {"photos", "amenities", "emails"}:
            if len(value) >= len(merged[key]):
                merged[key] = value
        elif key == "detail_fetched":
            merged[key] = bool(merged[key]) or bool(value)
        elif value not in (None, "", []):
            merged[key] = value
    return Listing.model_validate(merged)


class Registry:
    """Thread-safe wrapper around one SQLite connection (WAL mode)."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())

    # ------------------------------------------------------------ leads

    def upsert_listing(self, listing: Listing) -> bool:
        """Insert or merge a listing. Returns True when the lead is new."""
        now = utcnow().isoformat()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT listing FROM leads WHERE lead_id=?", (listing.lead_id,)
            ).fetchone()
            if row is not None:
                listing = merge_listings(Listing.model_validate_json(row["listing"]), listing)
            values = (
                listing.name,
                listing.city,
                listing.country_code,
                listing.property_type,
                listing.website,
                listing.model_dump_json(),
                now,
                listing.lead_id,
            )
            if row is not None:
                conn.execute(
                    "UPDATE leads SET name=?, city=?, country_code=?, property_type=?, "
                    "website=?, listing=?, updated_at=? WHERE lead_id=?",
                    values,
                )
                return False
            conn.execute(
                "INSERT INTO leads(name, city, country_code, property_type, website, listing, "
                "updated_at, lead_id, source, source_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (*values, listing.source, listing.source_id, now),
            )
            return True

    @staticmethod
    def _lead(row: sqlite3.Row) -> LeadRecord:
        score = None
        if row["score"] is not None and row["tier"] is not None:
            score = LeadScore(
                score=row["score"],
                tier=row["tier"],
                reasons=json.loads(row["score_reasons"] or "[]"),
            )
        return LeadRecord(
            listing=Listing.model_validate_json(row["listing"]),
            stage=row["stage"],
            consent=row["consent"],
            score=score,
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def get_lead(self, lead_id: str) -> LeadRecord | None:
        rows = self.query("SELECT * FROM leads WHERE lead_id=?", (lead_id,))
        return self._lead(rows[0]) if rows else None

    def list_leads(
        self,
        *,
        source: str | None = None,
        stage: str | None = None,
        tier_at_least: str | None = None,
        country_code: str | None = None,
        limit: int | None = None,
    ) -> list[LeadRecord]:
        """Leads ordered by score (best first), unscored last, then by discovery time."""
        clauses: list[str] = []
        params: list[Any] = []
        if source:
            clauses.append("source=?")
            params.append(source)
        if stage:
            clauses.append("stage=?")
            params.append(stage)
        if tier_at_least:
            clauses.append("tier IS NOT NULL AND tier<=?")
            params.append(tier_at_least)
        if country_code:
            clauses.append("country_code=?")
            params.append(country_code.upper())
        sql = "SELECT * FROM leads"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY score IS NULL, score DESC, created_at"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [self._lead(row) for row in self.query(sql, tuple(params))]

    def set_stage(self, lead_id: str, stage: LeadStage) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE leads SET stage=?, updated_at=? WHERE lead_id=?",
                (stage, utcnow().isoformat(), lead_id),
            )

    def set_score(self, lead_id: str, score: LeadScore) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE leads SET score=?, tier=?, score_reasons=?, updated_at=? WHERE lead_id=?",
                (
                    score.score,
                    score.tier,
                    json.dumps(score.reasons, ensure_ascii=False),
                    utcnow().isoformat(),
                    lead_id,
                ),
            )

    def set_consent(self, lead_id: str, consent: ConsentState) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE leads SET consent=?, updated_at=? WHERE lead_id=?",
                (consent, utcnow().isoformat(), lead_id),
            )

    # ------------------------------------------------------------ contacts

    def replace_contacts(self, lead_id: str, contacts: list[Contact]) -> None:
        now = utcnow().isoformat()
        with self._tx() as conn:
            conn.execute("DELETE FROM contacts WHERE lead_id=?", (lead_id,))
            conn.executemany(
                "INSERT OR REPLACE INTO contacts(lead_id, email, kind, origin, source_url, score, "
                "mx_ok, created_at) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (
                        lead_id,
                        c.email,
                        c.kind,
                        c.origin,
                        c.source_url,
                        c.score,
                        None if c.mx_ok is None else int(c.mx_ok),
                        now,
                    )
                    for c in contacts
                ],
            )

    def contacts_for(self, lead_id: str) -> list[Contact]:
        """Contacts of a lead, best first."""
        rows = self.query(
            "SELECT * FROM contacts WHERE lead_id=? ORDER BY score DESC, email", (lead_id,)
        )
        return [
            Contact(
                email=row["email"],
                kind=row["kind"],
                origin=row["origin"],
                source_url=row["source_url"],
                score=row["score"],
                mx_ok=None if row["mx_ok"] is None else bool(row["mx_ok"]),
            )
            for row in rows
        ]

    # ------------------------------------------------------------ media and previews

    def put_media(self, lead_id: str, kind: str, path: str, meta: dict[str, Any]) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO media(lead_id, kind, path, meta, created_at) "
                "VALUES(?,?,?,?,?)",
                (lead_id, kind, path, json.dumps(meta, ensure_ascii=False), utcnow().isoformat()),
            )

    def media_for(self, lead_id: str) -> dict[str, MediaRecord]:
        rows = self.query("SELECT * FROM media WHERE lead_id=?", (lead_id,))
        return {
            row["kind"]: MediaRecord(
                lead_id=row["lead_id"],
                kind=row["kind"],
                path=row["path"],
                meta=json.loads(row["meta"]),
                created_at=datetime.fromisoformat(row["created_at"]),
            )
            for row in rows
        }

    def put_preview(self, preview: PreviewRecord) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO previews(lead_id, token, url, published_at, expires_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(lead_id) DO UPDATE SET token=excluded.token, "
                "url=excluded.url, published_at=excluded.published_at, "
                "expires_at=excluded.expires_at",
                (
                    preview.lead_id,
                    preview.token,
                    preview.url,
                    preview.published_at.isoformat() if preview.published_at else None,
                    preview.expires_at.isoformat(),
                ),
            )

    @staticmethod
    def _preview(row: sqlite3.Row) -> PreviewRecord:
        return PreviewRecord(
            lead_id=row["lead_id"],
            token=row["token"],
            url=row["url"],
            published_at=_dt(row["published_at"]),
            expires_at=datetime.fromisoformat(row["expires_at"]),
        )

    def get_preview(self, lead_id: str) -> PreviewRecord | None:
        rows = self.query("SELECT * FROM previews WHERE lead_id=?", (lead_id,))
        return self._preview(rows[0]) if rows else None

    def list_previews(self) -> list[PreviewRecord]:
        return [self._preview(row) for row in self.query("SELECT * FROM previews")]

    def delete_preview(self, lead_id: str) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM previews WHERE lead_id=?", (lead_id,))

    # ------------------------------------------------------------ messages

    def add_message(self, message: OutreachMessage) -> int:
        with self._tx() as conn:
            cursor = conn.execute(
                "INSERT INTO messages(lead_id, channel, to_address, subject, body_text, "
                "body_html, status, compliance, preview_url, provider_id, error, created_at, "
                "approved_at, sent_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    message.lead_id,
                    message.channel,
                    message.to_address,
                    message.subject,
                    message.body_text,
                    message.body_html,
                    message.status,
                    message.compliance.model_dump_json() if message.compliance else None,
                    message.preview_url,
                    message.provider_id,
                    message.error,
                    message.created_at.isoformat(),
                    message.approved_at.isoformat() if message.approved_at else None,
                    message.sent_at.isoformat() if message.sent_at else None,
                ),
            )
            return int(cursor.lastrowid or 0)

    @staticmethod
    def _message(row: sqlite3.Row) -> OutreachMessage:
        return OutreachMessage(
            id=row["id"],
            lead_id=row["lead_id"],
            channel=row["channel"],
            to_address=row["to_address"],
            subject=row["subject"],
            body_text=row["body_text"],
            body_html=row["body_html"],
            status=row["status"],
            compliance=(
                ComplianceDecision.model_validate_json(row["compliance"])
                if row["compliance"]
                else None
            ),
            preview_url=row["preview_url"],
            provider_id=row["provider_id"],
            error=row["error"],
            created_at=datetime.fromisoformat(row["created_at"]),
            approved_at=_dt(row["approved_at"]),
            sent_at=_dt(row["sent_at"]),
        )

    def get_message(self, message_id: int) -> OutreachMessage | None:
        rows = self.query("SELECT * FROM messages WHERE id=?", (message_id,))
        return self._message(rows[0]) if rows else None

    def list_messages(
        self,
        *,
        status: MessageStatus | None = None,
        channel: Channel | None = None,
        lead_id: str | None = None,
    ) -> list[OutreachMessage]:
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (("status", status), ("channel", channel), ("lead_id", lead_id)):
            if value:
                clauses.append(f"{column}=?")
                params.append(value)
        sql = "SELECT * FROM messages"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        return [self._message(row) for row in self.query(sql + " ORDER BY id", tuple(params))]

    def update_message(self, message_id: int, **fields: Any) -> None:
        """Set columns of one message. datetimes and ComplianceDecision are serialized."""
        allowed = {
            "to_address",
            "subject",
            "body_text",
            "body_html",
            "status",
            "compliance",
            "preview_url",
            "provider_id",
            "error",
            "approved_at",
            "sent_at",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown message columns: {sorted(unknown)}")
        if not fields:
            return
        values: list[Any] = []
        for value in fields.values():
            if isinstance(value, datetime):
                values.append(value.isoformat())
            elif isinstance(value, ComplianceDecision):
                values.append(value.model_dump_json())
            else:
                values.append(value)
        assignments = ", ".join(f"{column}=?" for column in fields)
        with self._tx() as conn:
            conn.execute(f"UPDATE messages SET {assignments} WHERE id=?", (*values, message_id))

    def sent_count_since(self, since: datetime, *, domain: str | None = None) -> int:
        """Emails sent since ``since``; with ``domain`` only those to that recipient domain."""
        sql = "SELECT COUNT(*) AS n FROM messages WHERE channel='email' AND sent_at>=?"
        params: list[Any] = [since.isoformat()]
        if domain:
            sql += " AND lower(to_address) LIKE ?"
            params.append(f"%@{domain.lower()}")
        return int(self.query(sql, tuple(params))[0]["n"])

    def last_sent_at(self) -> datetime | None:
        rows = self.query("SELECT MAX(sent_at) AS t FROM messages WHERE channel='email'")
        return _dt(rows[0]["t"])

    def was_contacted(self, lead_id: str, *, address: str | None = None) -> bool:
        """True when this lead, or this address through any lead, already got a message."""
        if self.query(
            "SELECT 1 FROM messages WHERE lead_id=? AND status='sent' LIMIT 1", (lead_id,)
        ):
            return True
        return bool(
            address
            and self.query(
                "SELECT 1 FROM messages WHERE lower(to_address)=? AND status='sent' LIMIT 1",
                (address.lower(),),
            )
        )

    # ------------------------------------------------------------ suppressions

    def suppress(self, address: str, reason: str) -> None:
        """Never email this address again. ``@example.com`` suppresses a whole domain."""
        address = address.strip().lower()
        kind = "domain" if address.startswith("@") else "email"
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO suppressions(address, kind, reason, created_at) VALUES(?,?,?,?) "
                "ON CONFLICT(address) DO NOTHING",
                (address, kind, reason, utcnow().isoformat()),
            )

    def unsuppress(self, address: str) -> bool:
        with self._tx() as conn:
            cursor = conn.execute(
                "DELETE FROM suppressions WHERE address=?", (address.strip().lower(),)
            )
            return cursor.rowcount > 0

    def suppression_reason(self, email: str) -> str | None:
        """Why ``email`` must not be contacted, or None when it may be."""
        email = email.strip().lower()
        domain = "@" + email.rsplit("@", 1)[-1]
        rows = self.query(
            "SELECT reason FROM suppressions WHERE address IN (?, ?) ORDER BY kind DESC",
            (email, domain),
        )
        return str(rows[0]["reason"]) if rows else None

    def list_suppressions(self) -> list[tuple[str, str, str]]:
        """(address, reason, created_at) rows, newest first."""
        rows = self.query(
            "SELECT address, reason, created_at FROM suppressions ORDER BY created_at DESC"
        )
        return [(row["address"], row["reason"], row["created_at"]) for row in rows]

    # ------------------------------------------------------------ events

    def add_event(
        self, lead_id: str | None, type_: str, data: dict[str, Any] | None = None
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO events(lead_id, type, data, created_at) VALUES(?,?,?,?)",
                (
                    lead_id,
                    type_,
                    json.dumps(data or {}, ensure_ascii=False, default=str),
                    utcnow().isoformat(),
                ),
            )

    def events_for(self, lead_id: str) -> list[tuple[str, dict[str, Any], str]]:
        rows = self.query(
            "SELECT type, data, created_at FROM events WHERE lead_id=? ORDER BY id", (lead_id,)
        )
        return [(row["type"], json.loads(row["data"]), row["created_at"]) for row in rows]

    # ------------------------------------------------------------ tours

    def create_tour(self, tour_id: str, config: TourConfig, media_root: str) -> TourRecord:
        now = utcnow().isoformat()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO tours(tour_id, slug, lead_id, status, config, media_root, "
                "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    tour_id,
                    config.slug,
                    config.lead_id,
                    "queued",
                    config.model_dump_json(),
                    media_root,
                    now,
                    now,
                ),
            )
        tour = self.get_tour(tour_id)
        assert tour is not None
        return tour

    @staticmethod
    def _tour(row: sqlite3.Row) -> TourRecord:
        return TourRecord(
            tour_id=row["tour_id"],
            slug=row["slug"],
            lead_id=row["lead_id"],
            status=row["status"],
            config=TourConfig.model_validate_json(row["config"]),
            media_root=row["media_root"],
            repo=row["repo"],
            hostname=row["hostname"],
            error=row["error"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            live_at=_dt(row["live_at"]),
        )

    def get_tour(self, tour_id_or_slug: str) -> TourRecord | None:
        rows = self.query(
            "SELECT * FROM tours WHERE tour_id=? OR slug=?", (tour_id_or_slug, tour_id_or_slug)
        )
        return self._tour(rows[0]) if rows else None

    def list_tours(self, *, status: TourStatus | None = None) -> list[TourRecord]:
        if status:
            rows = self.query("SELECT * FROM tours WHERE status=? ORDER BY created_at", (status,))
        else:
            rows = self.query("SELECT * FROM tours ORDER BY created_at")
        return [self._tour(row) for row in rows]

    def update_tour(self, tour_id: str, **fields: Any) -> None:
        allowed = {"status", "config", "media_root", "repo", "hostname", "error", "live_at"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown tour columns: {sorted(unknown)}")
        values: list[Any] = []
        for value in fields.values():
            if isinstance(value, datetime):
                values.append(value.isoformat())
            elif isinstance(value, TourConfig):
                values.append(value.model_dump_json())
            else:
                values.append(value)
        assignments = ", ".join(f"{column}=?" for column in (*fields, "updated_at"))
        with self._tx() as conn:
            conn.execute(
                f"UPDATE tours SET {assignments} WHERE tour_id=?",
                (*values, utcnow().isoformat(), tour_id),
            )

    def delete_tour(self, tour_id: str) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM tours WHERE tour_id=?", (tour_id,))

    def get_step(self, tour_id: str, key: str) -> TourStep:
        rows = self.query("SELECT * FROM tour_steps WHERE tour_id=? AND key=?", (tour_id, key))
        if not rows:
            return TourStep(key=key)
        row = rows[0]
        return TourStep(
            key=row["key"],
            status=row["status"],
            attempts=row["attempts"],
            error=row["error"],
            output=json.loads(row["output"]),
            started_at=_dt(row["started_at"]),
            finished_at=_dt(row["finished_at"]),
        )

    def steps_for(self, tour_id: str) -> dict[str, TourStep]:
        rows = self.query("SELECT key FROM tour_steps WHERE tour_id=?", (tour_id,))
        return {row["key"]: self.get_step(tour_id, row["key"]) for row in rows}

    def set_step(
        self,
        tour_id: str,
        key: str,
        status: StepStatus,
        *,
        error: str | None = None,
        output: dict[str, Any] | None = None,
        count_attempt: bool = False,
    ) -> None:
        """Record a step transition. ``running`` stamps started_at; done/failed/skipped stamp
        finished_at. ``output`` replaces the stored output when given."""
        now = utcnow().isoformat()
        current = self.get_step(tour_id, key)
        started = (
            now
            if status == "running"
            else (current.started_at.isoformat() if current.started_at else None)
        )
        finished = now if status in ("done", "failed", "skipped") else None
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO tour_steps(tour_id, key, status, attempts, error, output, "
                "started_at, finished_at) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(tour_id, key) DO UPDATE SET status=excluded.status, "
                "attempts=excluded.attempts, error=excluded.error, output=excluded.output, "
                "started_at=excluded.started_at, finished_at=excluded.finished_at",
                (
                    tour_id,
                    key,
                    status,
                    current.attempts + (1 if count_attempt else 0),
                    error,
                    json.dumps(
                        output if output is not None else current.output,
                        ensure_ascii=False,
                        default=str,
                    ),
                    started,
                    finished,
                ),
            )

    # ------------------------------------------------------------ reasoning accounting

    def record_llm_call(self, rec: LLMCallRecord) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO llm_calls(key, lead_id, task, backend, model, prompt_chars, "
                "input_tokens, output_tokens, cached_input_tokens, reasoning_tokens, cost_usd, "
                "duration_s, cache_hit, attempts, status, error, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rec.key,
                    rec.lead_id,
                    rec.task,
                    rec.backend,
                    rec.model,
                    rec.prompt_chars,
                    rec.usage.input_tokens,
                    rec.usage.output_tokens,
                    rec.usage.cached_input_tokens,
                    rec.usage.reasoning_tokens,
                    rec.usage.cost_usd,
                    rec.duration_s,
                    int(rec.cache_hit),
                    rec.attempts,
                    rec.status,
                    rec.error,
                    rec.created_at.isoformat(),
                ),
            )

    def cache_get(self, key: str) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
        rows = self.query("SELECT response, usage FROM llm_cache WHERE key=?", (key,))
        if not rows:
            return None
        usage = json.loads(rows[0]["usage"]) if rows[0]["usage"] else None
        return json.loads(rows[0]["response"]), usage

    def cache_put(
        self,
        key: str,
        backend: str,
        model: str | None,
        task: str,
        response: dict[str, Any],
        usage: dict[str, Any] | None,
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO llm_cache(key, backend, model, task, response, usage, "
                "created_at) VALUES(?,?,?,?,?,?,?)",
                (
                    key,
                    backend,
                    model,
                    task,
                    json.dumps(response, ensure_ascii=False),
                    json.dumps(usage) if usage is not None else None,
                    utcnow().isoformat(),
                ),
            )
