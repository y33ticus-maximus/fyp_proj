"""Opt-in Telegram alerts for newly created PPE violation incidents.

No extra dependencies: uses httpx, already required by the FastAPI backend.
Uses SQLite/Postgres triggers and a delivery queue so both manual analysis and
live-camera incident creation can be observed if they insert into `incidents`.

Security:
- Keep TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in backend/.env (never commit).
- Only send photos if TELEGRAM_INCLUDE_EVIDENCE=true explicitly.
- These alerts represent AI observations that require human verification.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
from ppe_config import footwear_label
import re
import sqlite3
import threading
import time

import httpx
from fastapi import Request
from pg_compat import postgres_enabled, postgres_connection
from evidence_store import active_store

LOG = logging.getLogger("uvicorn.error")
SGT = timezone(timedelta(hours=8))
EVIDENCE_NAME = re.compile(r"^/api/evidence/([0-9a-f]{32}\.jpg)$")
TRIGGER_NAME = "ppe_telegram_queue_new_violation"
UPDATE_TRIGGER_NAME = "ppe_telegram_queue_first_violation"


def enabled_env(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def short(value: object, length: int = 90) -> str:
    return " ".join(str(value if value is not None else "—").split())[:length]


class RetryableDeliveryError(RuntimeError):
    """Telegram explicitly rejected the request, or no request was sent."""

    def __init__(self, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class PermanentDeliveryError(RuntimeError):
    """Telegram rejected the request; changing credentials/config may be required."""


class UncertainDeliveryError(RuntimeError):
    """Request may have been accepted; do not retry automatically."""


class TelegramIncidentNotifier:
    def __init__(self, db_path: Path, evidence_dir: Path):
        self.db_path = Path(db_path)
        self.evidence_dir = Path(evidence_dir)
        self.use_postgres = postgres_enabled()
        self.enabled = enabled_env("TELEGRAM_ENABLED")
        self.token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.include_evidence = enabled_env("TELEGRAM_INCLUDE_EVIDENCE")
        self.active = bool(self.enabled and self.token and self.chat_id)
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    @contextmanager
    def _connect(self):
        if self.use_postgres:
            with postgres_connection() as conn:
                yield conn
            return
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _configure(self) -> None:
        """Install queue triggers without enqueuing historic incidents."""
        if self.use_postgres:
            self._configure_postgres()
            return
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS telegram_alert_outbox (
                    incident_id INTEGER PRIMARY KEY REFERENCES incidents(id),
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    due_at REAL NOT NULL DEFAULT 0,
                    claimed_at REAL,
                    last_error TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    sent_at TEXT,
                    telegram_message_id INTEGER,
                    delivery_method TEXT,
                    last_attempt_at TEXT
                )
            """)
            # In-place migration: existing queues and sent records are retained.
            columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(telegram_alert_outbox)")
            }
            for name, sql_type in (
                ("telegram_message_id", "INTEGER"),
                ("delivery_method", "TEXT"),
                ("last_attempt_at", "TEXT"),
            ):
                if name not in columns:
                    conn.execute(
                        f"ALTER TABLE telegram_alert_outbox "
                        f"ADD COLUMN {name} {sql_type}"
                    )
            # Refresh on restart: turning Telegram off really disables it.
            conn.execute(f"DROP TRIGGER IF EXISTS {TRIGGER_NAME}")
            conn.execute(f"DROP TRIGGER IF EXISTS {UPDATE_TRIGGER_NAME}")
            if self.active:
                conn.execute(f"""
                    CREATE TRIGGER {TRIGGER_NAME}
                    AFTER INSERT ON incidents
                    WHEN NEW.legacy_key IS NULL AND substr(COALESCE(NEW.model,''),1,11) <> 'SIMULATION:' AND (
                        NEW.helmet_violation = 'yes' OR
                        NEW.vest_violation = 'yes' OR
                        NEW.boots_violation = 'yes'
                    )
                    BEGIN
                        INSERT OR IGNORE INTO telegram_alert_outbox (incident_id)
                        VALUES (NEW.id);
                    END
                """)
                # A video incident might begin as unclear, then become a clear
                # violation on a later frame. Send once on that transition too.
                conn.execute(f"""
                    CREATE TRIGGER {UPDATE_TRIGGER_NAME}
                    AFTER UPDATE OF helmet_violation, vest_violation, boots_violation
                    ON incidents
                    WHEN NEW.legacy_key IS NULL AND substr(COALESCE(NEW.model,''),1,11) <> 'SIMULATION:'
                      AND (
                        NEW.helmet_violation = 'yes' OR
                        NEW.vest_violation = 'yes' OR
                        NEW.boots_violation = 'yes'
                      )
                      AND NOT (
                        COALESCE(OLD.helmet_violation, '') = 'yes' OR
                        COALESCE(OLD.vest_violation, '') = 'yes' OR
                        COALESCE(OLD.boots_violation, '') = 'yes'
                      )
                    BEGIN
                        INSERT OR IGNORE INTO telegram_alert_outbox (incident_id)
                        VALUES (NEW.id);
                    END
                """)
                # A crash could happen after Telegram accepted an alert but
                # before SQLite recorded its confirmation. Do not automatically
                # resend an abandoned "sending" claim: it may duplicate alerts.
                conn.execute("""
                    UPDATE telegram_alert_outbox
                    SET status='uncertain', claimed_at=NULL,
                        last_error='Backend stopped during an active send; '
                                   || 'check Telegram before manually retrying.'
                    WHERE status='sending'
                """)

    def _configure_postgres(self) -> None:
        """PostgreSQL equivalent of the original SQLite Telegram queue triggers."""
        with self._connect() as conn:
            # Outbox already exists when postgres_schema.sql is applied.
            conn.execute("ALTER TABLE telegram_alert_outbox ADD COLUMN IF NOT EXISTS telegram_message_id BIGINT")
            conn.execute("ALTER TABLE telegram_alert_outbox ADD COLUMN IF NOT EXISTS delivery_method TEXT")
            conn.execute("ALTER TABLE telegram_alert_outbox ADD COLUMN IF NOT EXISTS last_attempt_at TEXT")
            conn.execute(f"DROP TRIGGER IF EXISTS {TRIGGER_NAME} ON incidents")
            conn.execute(f"DROP TRIGGER IF EXISTS {UPDATE_TRIGGER_NAME} ON incidents")
            if self.active:
                conn.execute("""
                    CREATE OR REPLACE FUNCTION ppe_queue_telegram_new_incident()
                    RETURNS TRIGGER AS $ppe$
                    BEGIN
                        IF NEW.legacy_key IS NULL AND substr(COALESCE(NEW.model,''),1,11) <> 'SIMULATION:' AND
                           (NEW.helmet_violation='yes' OR NEW.vest_violation='yes'
                            OR NEW.boots_violation='yes') THEN
                            IF TG_OP='INSERT' THEN
                                INSERT INTO telegram_alert_outbox (incident_id)
                                VALUES (NEW.id) ON CONFLICT DO NOTHING;
                            ELSIF NOT (
                                COALESCE(OLD.helmet_violation,'')='yes' OR
                                COALESCE(OLD.vest_violation,'')='yes' OR
                                COALESCE(OLD.boots_violation,'')='yes') THEN
                                INSERT INTO telegram_alert_outbox (incident_id)
                                VALUES (NEW.id) ON CONFLICT DO NOTHING;
                            END IF;
                        END IF;
                        RETURN NEW;
                    END;
                    $ppe$ LANGUAGE plpgsql
                """)
                conn.execute(f"""
                    CREATE TRIGGER {TRIGGER_NAME}
                    AFTER INSERT ON incidents
                    FOR EACH ROW EXECUTE FUNCTION ppe_queue_telegram_new_incident()
                """)
                conn.execute(f"""
                    CREATE TRIGGER {UPDATE_TRIGGER_NAME}
                    AFTER UPDATE OF helmet_violation, vest_violation, boots_violation
                    ON incidents FOR EACH ROW
                    EXECUTE FUNCTION ppe_queue_telegram_new_incident()
                """)
                conn.execute("""
                    UPDATE telegram_alert_outbox
                    SET status='uncertain', claimed_at=NULL,
                        last_error='Backend stopped during an active send; check Telegram before manually retrying.'
                    WHERE status='sending'
                """)

    def start(self) -> None:
        if self.enabled and not self.active:
            LOG.warning("Telegram is enabled but token/chat ID is missing; alerts are disabled.")
        self._configure()
        if not self.active:
            LOG.info("Telegram incident alerts are disabled.")
            return
        self.stop_event.clear()
        self.thread = threading.Thread(
            name="ppe-telegram-notifier", target=self._run, daemon=True
        )
        self.thread.start()
        LOG.info(
            "Telegram incident notifications enabled (photos %s).",
            "enabled" if self.include_evidence else "disabled",
        )

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)
            self.thread = None

    def _claim(self) -> dict | None:
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # No Telegram alert is needed for an incident already closed.
            conn.execute("""
                UPDATE telegram_alert_outbox
                SET status='skipped'
                WHERE status='pending' AND incident_id IN (
                    SELECT id FROM incidents
                    WHERE status IN ('Resolved', 'Dismissed', 'Archived') OR substr(COALESCE(model,''),1,11) = 'SIMULATION:'
                )
            """)
            row = conn.execute("""
                SELECT q.incident_id, i.*
                FROM telegram_alert_outbox q
                JOIN incidents i ON i.id=q.incident_id
                WHERE q.status='pending' AND q.due_at<=? AND substr(COALESCE(i.model,''),1,11) <> 'SIMULATION:'
                ORDER BY q.incident_id
                LIMIT 1
            """, (now,)).fetchone()
            if row:
                conn.execute("""
                    UPDATE telegram_alert_outbox
                    SET status='sending', claimed_at=?, attempts=attempts+1,
                        last_attempt_at=CURRENT_TIMESTAMP
                    WHERE incident_id=? AND status='pending'
                """, (now, row["incident_id"]))
            return dict(row) if row else None

    @staticmethod
    def _message(row: dict) -> str:
        missing = [
            label for key, label in [
                ("helmet_violation", "Helmet"),
                ("vest_violation", "Safety vest"),
                ("boots_violation", footwear_label(row.get("ppe_config_json")) if row.get("ppe_config_json") else "Protective boots (visual)"),
            ] if row.get(key) == "yes"
        ]
        try:
            local = datetime.fromisoformat(
                str(row["created_at"]).replace("Z", "+00:00")
            )
            if local.tzinfo is None:
                local = local.replace(tzinfo=timezone.utc)
            time_sgt = local.astimezone(SGT).strftime("%d %b %Y, %H:%M SGT")
        except (ValueError, TypeError):
            time_sgt = short(row.get("created_at"))

        return (
            "⚠️ PPE Safety Monitor — New AI Alert\n\n"
            f"Incident: #{row['incident_id']}\n"
            f"Concern: {', '.join(missing)}\n"
            f"Camera: {short(row.get('camera'))}\n"
            f"Location: {short(row.get('location'))}\n"
            f"Workers observed: {short(row.get('worker_count'))}\n"
            f"Time: {time_sgt}\n\n"
            "Status: Awaiting human verification.\n"
            "AI results are not confirmed safety findings."
        )

    def _send(self, row: dict) -> tuple[int | None, str]:
        """Send a single Telegram message and return (message_id, method).

        Only retry when Telegram clearly did not accept the request.
        A read timeout/ambiguous transport failure is deliberately not retried:
        Telegram's Bot API does not offer a client idempotency key.
        """
        # Development-only Telegram outage simulation.
        if (Path(__file__).resolve().parent / ".telegram_simulate_offline.flag").exists():
            raise RetryableDeliveryError(
                "SIMULATED: Telegram connection unavailable"
            )

        message = self._message(row)
        evidence_url = str(row.get("evidence_url") or "")
        match = EVIDENCE_NAME.fullmatch(evidence_url)
        image_path = self.evidence_dir / match.group(1) if match else None
        if self.include_evidence and match and active_store() is not None:
            image_path = active_store().ensure_local(match.group(1))

        endpoint = "sendMessage"
        try:
            with httpx.Client(timeout=15) as client:
                if self.include_evidence and image_path and image_path.is_file():
                    endpoint = "sendPhoto"
                    with image_path.open("rb") as photo:
                        response = client.post(
                            f"https://api.telegram.org/bot{self.token}/{endpoint}",
                            data={"chat_id": self.chat_id, "caption": message[:1024]},
                            files={"photo": ("ppe-evidence.jpg", photo, "image/jpeg")},
                        )
                else:
                    response = client.post(
                        f"https://api.telegram.org/bot{self.token}/{endpoint}",
                        data={"chat_id": self.chat_id, "text": message},
                    )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            # Connection establishment failed; Telegram did not accept a request.
            raise RetryableDeliveryError("Could not establish a Telegram connection") from None
        except (httpx.RequestError, httpx.TimeoutException):
            # This also covers read/write timeouts and mid-stream disconnections.
            # We cannot know whether Telegram accepted the request.
            raise UncertainDeliveryError(
                "Telegram response unknown after a network/timeout error; "
                "check the chat before manually retrying"
            ) from None
        except OSError:
            raise PermanentDeliveryError("Could not read the saved evidence file") from None

        try:
            payload = response.json()
        except (ValueError, TypeError):
            raise UncertainDeliveryError(
                "Telegram response could not be decoded; check the chat"
            ) from None

        if not isinstance(payload, dict):
            raise UncertainDeliveryError("Unexpected Telegram API response shape")

        code = response.status_code
        api_code = payload.get("error_code")

        if code == 429 or api_code == 429:
            parameters = payload.get("parameters") or {}
            delay = parameters.get("retry_after") if isinstance(parameters, dict) else None
            try:
                delay = max(1, min(int(delay), 3600))
            except (ValueError, TypeError):
                delay = None
            raise RetryableDeliveryError("Telegram rate limit (HTTP 429)", delay)

        if code >= 500:
            raise UncertainDeliveryError(
                f"Telegram server HTTP {code}; delivery not confirmed"
            )

        if code != 200 or payload.get("ok") is not True:
            # A definite API rejection; retrying an unchanged request won't help.
            raise PermanentDeliveryError(
                f"Telegram rejected the alert (HTTP {code})"
            )

        result = payload.get("result")
        message_id = result.get("message_id") if isinstance(result, dict) else None
        try:
            message_id = int(message_id) if message_id is not None else None
        except (TypeError, ValueError):
            message_id = None
        return message_id, endpoint

    def _finish(
        self,
        incident_id: int,
        error: Exception | None,
        delivery: tuple[int | None, str] | None = None,
    ) -> None:
        with self._connect() as conn:
            if error is None:
                message_id, method = delivery or (None, None)
                conn.execute("""
                    UPDATE telegram_alert_outbox
                    SET status='sent', sent_at=CURRENT_TIMESTAMP,
                        claimed_at=NULL, last_error=NULL,
                        telegram_message_id=?, delivery_method=?
                    WHERE incident_id=? AND status='sending'
                """, (message_id, method, incident_id))
                LOG.info("Telegram API accepted alert for incident #%s.", incident_id)
                return

            count = conn.execute(
                "SELECT attempts FROM telegram_alert_outbox WHERE incident_id=?",
                (incident_id,),
            ).fetchone()
            attempts = int(count["attempts"]) if count else 5

            if isinstance(error, UncertainDeliveryError):
                status = "uncertain"
                delay = 0
            elif isinstance(error, PermanentDeliveryError):
                status = "failed"
                delay = 0
            else:
                status = "failed" if attempts >= 5 else "pending"
                delay = min(5 * 2 ** max(0, attempts - 1), 300)
                if isinstance(error, RetryableDeliveryError) and error.retry_after:
                    delay = max(delay, error.retry_after)

            conn.execute("""
                UPDATE telegram_alert_outbox
                SET status=?, due_at=?, claimed_at=NULL, last_error=?
                WHERE incident_id=? AND status='sending'
            """, (status, time.time() + delay, str(error)[:240], incident_id))
            LOG.warning(
                "Telegram alert #%s: %s (attempt %s/5): %s",
                incident_id, status, attempts, error,
            )

    def delivery_status(self, limit: int = 50) -> dict:
        """Read-only diagnostic data; never exposes bot credentials."""
        limit = max(1, min(int(limit), 200))
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT incident_id, status, attempts, created_at, sent_at,
                       last_attempt_at, due_at, last_error,
                       telegram_message_id, delivery_method
                FROM telegram_alert_outbox
                ORDER BY incident_id DESC
                LIMIT ?
            """, (limit,)).fetchall()
            grouped = conn.execute("""
                SELECT status, COUNT(*) AS total
                FROM telegram_alert_outbox GROUP BY status
            """).fetchall()

        counts = {
            key: 0 for key in
            ("pending", "sending", "sent", "failed", "uncertain", "skipped")
        }
        for row in grouped:
            counts[row["status"]] = row["total"]

        deliveries = []
        for row in rows:
            record = dict(row)
            due = record.pop("due_at")
            record["next_retry_at"] = (
                datetime.fromtimestamp(due, timezone.utc).isoformat()
                if record["status"] == "pending" and due > time.time()
                else None
            )
            deliveries.append(record)

        return {
            "enabled": self.enabled,
            "active": self.active,
            "counts": counts,
            "deliveries": deliveries,
        }


    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                row = self._claim()
                if row:
                    failure = None
                    delivery = None
                    try:
                        delivery = self._send(row)
                    except Exception as error:
                        failure = error
                    self._finish(int(row["incident_id"]), failure, delivery)
                else:
                    self.stop_event.wait(2)
            except sqlite3.Error as error:
                LOG.warning("Telegram queue database error: %s", type(error).__name__)
                self.stop_event.wait(5)
            except Exception as error:
                LOG.warning("Telegram worker error: %s", type(error).__name__)
                self.stop_event.wait(5)

def install_telegram_status_routes(app, notifier: TelegramIncidentNotifier) -> None:
    """Attach the read-only local diagnostic route to your existing FastAPI app."""
    from fastapi import HTTPException, Query, Request

    @app.get("/api/telegram/deliveries")
    def telegram_deliveries(
        request: Request, limit: int = Query(50, ge=1, le=200)
    ):
        # Local-only until the dashboard has authenticated admin access.
        if (not os.getenv("PPE_DEMO_PASSWORD") and
            (not request.client or request.client.host not in {
                "127.0.0.1", "::1", "localhost"
            })):
            raise HTTPException(403, "Telegram delivery diagnostics are local-only.")
        return notifier.delivery_status(limit)


