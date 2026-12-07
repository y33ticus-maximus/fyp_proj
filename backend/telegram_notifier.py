"""Opt-in Telegram alerts for newly created PPE violation incidents.

No extra dependencies: uses httpx, already required by the FastAPI backend.
Uses an SQLite trigger and durable delivery queue so both manual analysis and
live-camera incident creation can be observed if they insert into `incidents`.

Security:
- Keep TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in backend/.env (never commit).
- Only send photos if TELEGRAM_INCLUDE_EVIDENCE=true explicitly.
- These alerts represent AI observations that require human verification.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

import httpx

LOG = logging.getLogger("uvicorn.error")
SGT = timezone(timedelta(hours=8))
EVIDENCE_NAME = re.compile(r"^/api/evidence/([0-9a-f]{32}\.jpg)$")
TRIGGER_NAME = "ppe_telegram_queue_new_violation"
UPDATE_TRIGGER_NAME = "ppe_telegram_queue_first_violation"


def enabled_env(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def short(value: object, length: int = 90) -> str:
    return " ".join(str(value if value is not None else "—").split())[:length]


class TelegramIncidentNotifier:
    def __init__(self, db_path: Path, evidence_dir: Path):
        self.db_path = Path(db_path)
        self.evidence_dir = Path(evidence_dir)
        self.enabled = enabled_env("TELEGRAM_ENABLED")
        self.token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.include_evidence = enabled_env("TELEGRAM_INCLUDE_EVIDENCE")
        self.active = bool(self.enabled and self.token and self.chat_id)
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _configure(self) -> None:
        """Install a new-incident SQLite trigger, never queue past incidents."""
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
                    sent_at TEXT
                )
            """)
            # Refresh on restart: turning Telegram off really disables it.
            conn.execute(f"DROP TRIGGER IF EXISTS {TRIGGER_NAME}")
            conn.execute(f"DROP TRIGGER IF EXISTS {UPDATE_TRIGGER_NAME}")
            if self.active:
                conn.execute(f"""
                    CREATE TRIGGER {TRIGGER_NAME}
                    AFTER INSERT ON incidents
                    WHEN NEW.legacy_key IS NULL AND (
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
                    WHEN NEW.legacy_key IS NULL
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
                # A restart may interrupt a send before it is marked as sent.
                # Retry an abandoned claim. Rare crash-time duplicates are possible.
                conn.execute("""
                    UPDATE telegram_alert_outbox
                    SET status='pending', claimed_at=NULL, due_at=0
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
                    WHERE status IN ('Resolved', 'Dismissed', 'Archived')
                )
            """)
            row = conn.execute("""
                SELECT q.incident_id, i.issue, i.location, i.camera, i.worker_count,
                       i.created_at, i.helmet_violation, i.vest_violation,
                       i.boots_violation, i.evidence_url
                FROM telegram_alert_outbox q
                JOIN incidents i ON i.id=q.incident_id
                WHERE q.status='pending' AND q.due_at<=?
                ORDER BY q.incident_id
                LIMIT 1
            """, (now,)).fetchone()
            if row:
                conn.execute("""
                    UPDATE telegram_alert_outbox
                    SET status='sending', claimed_at=?, attempts=attempts+1
                    WHERE incident_id=? AND status='pending'
                """, (now, row["incident_id"]))
            return dict(row) if row else None

    @staticmethod
    def _message(row: dict) -> str:
        missing = [
            label for key, label in [
                ("helmet_violation", "Helmet"),
                ("vest_violation", "Safety vest"),
                ("boots_violation", "Protective boots (visual)"),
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

    def _send(self, row: dict) -> None:
        """Send plain text by default; optionally attach a locally saved JPEG."""
        message = self._message(row)
        evidence_url = str(row.get("evidence_url") or "")
        match = EVIDENCE_NAME.fullmatch(evidence_url)
        image_path = self.evidence_dir / match.group(1) if match else None

        # Do not put the token-bearing URL into logs or surfaced exceptions.
        endpoint = "sendMessage"
        data = {"chat_id": self.chat_id, "text": message}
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
                        data=data,
                    )
            # Telegram can return a non-2xx error or an {ok:false} response.
            if response.status_code != 200:
                raise RuntimeError(f"Telegram HTTP {response.status_code}")
            if not response.json().get("ok"):
                raise RuntimeError("Telegram API reported an unsuccessful delivery")
        except httpx.TimeoutException:
            raise RuntimeError("Telegram request timed out") from None
        except httpx.RequestError:
            raise RuntimeError("Cannot reach Telegram API") from None
        except (ValueError, KeyError):
            raise RuntimeError("Invalid Telegram API response") from None

    def _finish(self, incident_id: int, error: Exception | None) -> None:
        with self._connect() as conn:
            if error is None:
                conn.execute("""
                    UPDATE telegram_alert_outbox
                    SET status='sent', sent_at=CURRENT_TIMESTAMP,
                        claimed_at=NULL, last_error=NULL
                    WHERE incident_id=?
                """, (incident_id,))
                LOG.info("Sent Telegram alert for incident #%s.", incident_id)
            else:
                count = conn.execute(
                    "SELECT attempts FROM telegram_alert_outbox WHERE incident_id=?",
                    (incident_id,),
                ).fetchone()
                attempts = int(count["attempts"]) if count else 5
                status = "failed" if attempts >= 5 else "pending"
                delay = min(5 * 2 ** max(0, attempts - 1), 300)
                conn.execute("""
                    UPDATE telegram_alert_outbox
                    SET status=?, due_at=?, claimed_at=NULL, last_error=?
                    WHERE incident_id=?
                """, (status, time.time() + delay, str(error)[:240], incident_id))
                LOG.warning(
                    "Telegram alert #%s %s (attempt %s/5): %s",
                    incident_id,
                    "failed permanently" if status == "failed" else "will retry",
                    attempts, error,
                )

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                row = self._claim()
                if row:
                    failure = None
                    try:
                        self._send(row)
                    except Exception as error:
                        failure = error
                    self._finish(int(row["incident_id"]), failure)
                else:
                    self.stop_event.wait(2)
            except sqlite3.Error as error:
                LOG.warning("Telegram queue database error: %s", type(error).__name__)
                self.stop_event.wait(5)
            except Exception as error:
                LOG.warning("Telegram worker error: %s", type(error).__name__)
                self.stop_event.wait(5)
