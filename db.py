"""SQLite persistence for users, licenses, daily usage and webhook audit logs.

The connection is opened lazily and guarded by a re-entrant lock so the module
can be shared safely by FastAPI worker threads and the asyncio event loop.

Note: on Render's free tier the disk is ephemeral. ``users.db`` survives
restarts/warm re-deploys only while the instance stays alive; a cold start or
redeploy starts from an empty database. Licenses are re-verified against
Gumroad and users can always run ``/unlock <key>`` again.
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from math_engine import SetupParams, apply_pnl

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    chat_id          INTEGER PRIMARY KEY,
    balance          REAL NOT NULL,
    risk_pct         REAL NOT NULL,
    daily_loss_limit REAL NOT NULL,
    max_drawdown     REAL NOT NULL,
    mode             TEXT NOT NULL DEFAULT 'forex',
    step             REAL NOT NULL DEFAULT 0.01,
    daily_pnl        REAL NOT NULL DEFAULT 0,
    peak_equity      REAL NOT NULL,
    current_equity   REAL NOT NULL,
    setup_at         TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS licenses (
    chat_id     INTEGER PRIMARY KEY,
    license_key TEXT NOT NULL,
    email       TEXT,
    status      TEXT NOT NULL DEFAULT 'active',
    verified_at TEXT,
    last_event  TEXT,
    updated_at  TEXT NOT NULL,
    -- 'one_time' or a subscription interval such as 'monthly' / 'yearly'
    -- ('subscription' when Gumroad reports a subscription without an interval).
    -- NULL for rows created before this column existed.
    billing     TEXT
);

CREATE INDEX IF NOT EXISTS idx_licenses_key ON licenses(license_key COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_licenses_email ON licenses(email COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS usage (
    chat_id INTEGER NOT NULL,
    day     TEXT NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, day)
);

CREATE TABLE IF NOT EXISTS webhook_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,
    event       TEXT NOT NULL,
    license_key TEXT,
    email       TEXT,
    matched     INTEGER NOT NULL DEFAULT 0,
    detail      TEXT
);
"""


# ---------------------------------------------------------------------------
# Time helpers (UTC ISO-8601 strings)
# ---------------------------------------------------------------------------


def utc_now_iso(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_utc(value: str | None) -> datetime | None:
    """Parse an ISO timestamp; naive timestamps are treated as UTC."""
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Row models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UserRow:
    chat_id: int
    balance: float
    risk_pct: float
    daily_loss_limit: float
    max_drawdown: float
    mode: str
    step: float
    daily_pnl: float
    peak_equity: float
    current_equity: float
    setup_at: str
    updated_at: str


@dataclass(frozen=True)
class LicenseRow:
    chat_id: int
    license_key: str
    email: str | None
    status: str
    verified_at: str | None
    last_event: str | None
    updated_at: str
    billing: str | None = None

    @property
    def is_active(self) -> bool:
        return self.status == "active"


def _user_from_row(row: sqlite3.Row) -> UserRow:
    return UserRow(
        chat_id=int(row["chat_id"]),
        balance=float(row["balance"]),
        risk_pct=float(row["risk_pct"]),
        daily_loss_limit=float(row["daily_loss_limit"]),
        max_drawdown=float(row["max_drawdown"]),
        mode=str(row["mode"]),
        step=float(row["step"]),
        daily_pnl=float(row["daily_pnl"]),
        peak_equity=float(row["peak_equity"]),
        current_equity=float(row["current_equity"]),
        setup_at=str(row["setup_at"]),
        updated_at=str(row["updated_at"]),
    )


def _license_from_row(row: sqlite3.Row) -> LicenseRow:
    return LicenseRow(
        chat_id=int(row["chat_id"]),
        license_key=str(row["license_key"]),
        email=(str(row["email"]) if row["email"] else None),
        status=str(row["status"]),
        verified_at=(str(row["verified_at"]) if row["verified_at"] else None),
        last_event=(str(row["last_event"]) if row["last_event"] else None),
        updated_at=str(row["updated_at"]),
        billing=(str(row["billing"]) if row["billing"] else None),
    )


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------


class Database:
    def __init__(self, path: str | Path = "users.db") -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    # -- connection management ------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        if self.path != ":memory:":
            parent = Path(self.path).parent
            if str(parent) not in ("", "."):
                parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            if self.path != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.executescript(SCHEMA)
            self._migrate(conn)
            conn.commit()
        except Exception:
            conn.close()
            raise
        self._conn = conn
        return conn

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Additive migrations for databases created by earlier versions."""
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(licenses)")}
        if "billing" not in columns:
            conn.execute("ALTER TABLE licenses ADD COLUMN billing TEXT")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    # -- users ----------------------------------------------------------------

    def save_setup(self, chat_id: int, params: SetupParams, now: str) -> UserRow:
        """Save ``/setup`` and reset tracked P/L, equity and peak equity."""
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO users (
                    chat_id, balance, risk_pct, daily_loss_limit, max_drawdown,
                    mode, step, daily_pnl, peak_equity, current_equity, setup_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    balance = excluded.balance,
                    risk_pct = excluded.risk_pct,
                    daily_loss_limit = excluded.daily_loss_limit,
                    max_drawdown = excluded.max_drawdown,
                    mode = excluded.mode,
                    step = excluded.step,
                    daily_pnl = 0,
                    peak_equity = excluded.peak_equity,
                    current_equity = excluded.current_equity,
                    setup_at = excluded.setup_at,
                    updated_at = excluded.updated_at
                """,
                (
                    int(chat_id),
                    params.balance,
                    params.risk_pct,
                    params.daily_loss_limit,
                    params.max_drawdown,
                    params.mode,
                    params.step,
                    params.balance,
                    params.balance,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (int(chat_id),)).fetchone()
        assert row is not None
        return _user_from_row(row)

    def get_user(self, chat_id: int) -> UserRow | None:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (int(chat_id),)).fetchone()
        return _user_from_row(row) if row is not None else None

    def record_pnl(self, chat_id: int, amount: float, now: str) -> UserRow | None:
        """Atomically add ``amount`` to daily P/L and equity, updating peak."""
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (int(chat_id),)).fetchone()
            if row is None:
                return None
            user = _user_from_row(row)
            new_daily, new_equity, new_peak = apply_pnl(
                user.daily_pnl, user.current_equity, user.peak_equity, amount
            )
            conn.execute(
                """
                UPDATE users
                   SET daily_pnl = ?, current_equity = ?, peak_equity = ?, updated_at = ?
                 WHERE chat_id = ?
                """,
                (new_daily, new_equity, new_peak, now, int(chat_id)),
            )
            updated = conn.execute(
                "SELECT * FROM users WHERE chat_id = ?", (int(chat_id),)
            ).fetchone()
        assert updated is not None
        return _user_from_row(updated)

    def reset_daily(self, chat_id: int, now: str) -> UserRow | None:
        """Reset daily P/L for a new trading day. Equity/peak (drawdown) stay."""
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (int(chat_id),)).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE users SET daily_pnl = 0, updated_at = ? WHERE chat_id = ?",
                (now, int(chat_id)),
            )
            updated = conn.execute(
                "SELECT * FROM users WHERE chat_id = ?", (int(chat_id),)
            ).fetchone()
        assert updated is not None
        return _user_from_row(updated)

    # -- licenses -------------------------------------------------------------

    def get_license(self, chat_id: int) -> LicenseRow | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM licenses WHERE chat_id = ?", (int(chat_id),)
            ).fetchone()
        return _license_from_row(row) if row is not None else None

    def upsert_license(
        self,
        chat_id: int,
        license_key: str,
        email: str | None,
        status: str,
        verified_at: str | None,
        last_event: str | None,
        now: str,
        *,
        billing: str | None = None,
    ) -> LicenseRow:
        key = license_key.strip()
        email_clean = email.strip() if email and email.strip() else None
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO licenses (
                    chat_id, license_key, email, status, verified_at, last_event, updated_at, billing
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    license_key = excluded.license_key,
                    email = excluded.email,
                    status = excluded.status,
                    verified_at = excluded.verified_at,
                    last_event = excluded.last_event,
                    updated_at = excluded.updated_at,
                    billing = COALESCE(excluded.billing, licenses.billing)
                """,
                (int(chat_id), key, email_clean, status, verified_at, last_event, now, billing),
            )
            row = conn.execute(
                "SELECT * FROM licenses WHERE chat_id = ?", (int(chat_id),)
            ).fetchone()
        assert row is not None
        return _license_from_row(row)

    def set_license_status(
        self,
        chat_id: int,
        status: str,
        last_event: str | None,
        now: str,
    ) -> LicenseRow | None:
        """Change status without refreshing ``verified_at`` (not a valid check)."""
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM licenses WHERE chat_id = ?", (int(chat_id),)
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                """
                UPDATE licenses
                   SET status = ?, last_event = ?, updated_at = ?
                 WHERE chat_id = ?
                """,
                (status, last_event, now, int(chat_id)),
            )
            updated = conn.execute(
                "SELECT * FROM licenses WHERE chat_id = ?", (int(chat_id),)
            ).fetchone()
        assert updated is not None
        return _license_from_row(updated)

    def _matching_license_rows(
        self, conn: sqlite3.Connection, license_key: str | None, email: str | None
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[str] = []
        if license_key and license_key.strip():
            clauses.append("license_key = ? COLLATE NOCASE")
            params.append(license_key.strip())
        if email and email.strip():
            clauses.append("(email IS NOT NULL AND email <> '' AND email = ? COLLATE NOCASE)")
            params.append(email.strip())
        if not clauses:
            return []
        sql = "SELECT * FROM licenses WHERE " + " OR ".join(clauses)
        return list(conn.execute(sql, params).fetchall())

    def activate_licenses(
        self,
        *,
        license_key: str | None,
        email: str | None,
        verified_at: str | None,
        last_event: str,
        now: str,
        billing: str | None = None,
    ) -> list[int]:
        """Set matching licenses active. ``verified_at=None`` forces a re-check."""
        with self._tx() as conn:
            rows = self._matching_license_rows(conn, license_key, email)
            chat_ids = [int(r["chat_id"]) for r in rows]
            for chat_id in chat_ids:
                conn.execute(
                    """
                    UPDATE licenses
                       SET status = 'active', verified_at = ?, last_event = ?, updated_at = ?,
                           billing = COALESCE(?, billing)
                     WHERE chat_id = ?
                    """,
                    (verified_at, last_event, now, billing, chat_id),
                )
        return chat_ids

    def record_license_event(
        self,
        *,
        license_key: str | None,
        email: str | None,
        last_event: str,
        now: str,
    ) -> list[int]:
        """Record an event that does not change access (e.g. subscription cancellation).

        Gumroad keeps a cancelled membership active until the end of the paid
        period, so ``status`` and ``verified_at`` are deliberately left alone
        until ``subscription_ended`` or the next API re-verification.
        """
        with self._tx() as conn:
            rows = self._matching_license_rows(conn, license_key, email)
            chat_ids = [int(r["chat_id"]) for r in rows]
            for chat_id in chat_ids:
                conn.execute(
                    "UPDATE licenses SET last_event = ?, updated_at = ? WHERE chat_id = ?",
                    (last_event, now, chat_id),
                )
        return chat_ids

    def revoke_licenses(
        self,
        *,
        license_key: str | None,
        email: str | None,
        status: str,
        last_event: str,
        now: str,
    ) -> list[int]:
        """Mark matching licenses as non-active (refunded/cancelled/...)."""
        with self._tx() as conn:
            rows = self._matching_license_rows(conn, license_key, email)
            chat_ids = [int(r["chat_id"]) for r in rows]
            for chat_id in chat_ids:
                conn.execute(
                    """
                    UPDATE licenses
                       SET status = ?, last_event = ?, updated_at = ?
                     WHERE chat_id = ?
                    """,
                    (status, last_event, now, chat_id),
                )
        return chat_ids

    # -- free tier usage ------------------------------------------------------

    def get_usage(self, chat_id: int, day: str) -> int:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT count FROM usage WHERE chat_id = ? AND day = ?", (int(chat_id), day)
            ).fetchone()
        return int(row["count"]) if row is not None else 0

    def consume_free_usage(self, chat_id: int, day: str, limit: int) -> tuple[bool, int]:
        """Atomically consume one free ``/size`` calculation.

        Returns ``(allowed, count_after_or_current_count)``. When the limit has
        already been reached nothing is incremented and ``(False, count)`` is
        returned.
        """
        with self._tx() as conn:
            row = conn.execute(
                "SELECT count FROM usage WHERE chat_id = ? AND day = ?", (int(chat_id), day)
            ).fetchone()
            count = int(row["count"]) if row is not None else 0
            if count >= limit:
                return False, count
            new_count = count + 1
            conn.execute(
                """
                INSERT INTO usage (chat_id, day, count) VALUES (?, ?, ?)
                ON CONFLICT(chat_id, day) DO UPDATE SET count = excluded.count
                """,
                (int(chat_id), day, new_count),
            )
            return True, new_count

    # -- webhook audit log ----------------------------------------------------

    def log_webhook_event(
        self,
        *,
        event: str,
        license_key: str | None,
        email: str | None,
        matched: int,
        detail: str | None,
        now: str,
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO webhook_events (received_at, event, license_key, email, matched, detail)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    event,
                    license_key.strip() if license_key else None,
                    email.strip().lower() if email else None,
                    int(matched),
                    detail,
                ),
            )
