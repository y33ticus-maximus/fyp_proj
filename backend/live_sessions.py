"""Live PPE monitoring session management.

Stage 2A: Sessions, settings, interruptions, events and history.
Stage 2B will add frame inference and episode processing.
"""

from datetime import datetime, timezone
import json
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from typing import Literal

from ppe_config import encode
from simulation import MODELS as SIMULATION_MODELS, sql_scope
from storage import utc_now


class StartSession(BaseModel):
    camera: str = Field(min_length=1, max_length=50)
    location: str = Field(min_length=1, max_length=100)
    model: str = Field(min_length=1, max_length=160)
    sampling_interval_seconds: int = Field(default=30, ge=1, le=300)


class IntervalChange(BaseModel):
    sampling_interval_seconds: int = Field(ge=1, le=300)


class Interruption(BaseModel):
    reason: Literal[
        "camera_disconnected",
        "browser_inactive",
        "processing_unavailable",
    ] = "camera_disconnected"


class MonitoringEvent(BaseModel):
    event_type: Literal["capture_skipped"]
    details: dict = Field(default_factory=dict)


class SessionError(Exception):
    def __init__(self, message, status_code=409):
        super().__init__(message)
        self.status_code = status_code


def elapsed_seconds(iso_timestamp):
    if not iso_timestamp:
        return None
    timestamp = datetime.fromisoformat(
        iso_timestamp.replace("Z", "+00:00")
    )
    return (
        datetime.now(timezone.utc) -
        timestamp.astimezone(timezone.utc)
    ).total_seconds()


class LiveSessions:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def _get(conn, session_id):
        row = conn.execute(
            "SELECT * FROM monitoring_sessions WHERE id=?",
            (session_id,),
        ).fetchone()

        if row is None:
            raise SessionError("Monitoring session not found.", 404)

        return dict(row)

    @staticmethod
    def _event(conn, session_id, event_type, details=None, incident_id=None):
        conn.execute("""
            INSERT INTO session_events (
                monitoring_session_id,
                event_type,
                occurred_at,
                details_json,
                incident_id
            ) VALUES (?, ?, ?, ?, ?)
        """, (
            session_id,
            event_type,
            utc_now(),
            json.dumps(details or {}, ensure_ascii=False),
            incident_id,
        ))

    def start(self, camera, location, model, interval):
        camera = camera.strip()
        location = location.strip()
        session_id = "S-" + uuid4().hex[:12]
        now = utc_now()

        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")

            existing = conn.execute("""
                SELECT id FROM monitoring_sessions
                WHERE camera=?
                  AND status IN ('running', 'interrupted')
                LIMIT 1
            """, (camera,)).fetchone()

            if existing:
                raise SessionError(
                    "This camera already has an active monitoring "
                    f"session: {existing['id']}."
                )

            location, config = self.store.resolve_location(location, conn)
            conn.execute("""
                INSERT INTO monitoring_sessions (
                    id, camera, location, model,
                    started_at, status,
                    sampling_interval_seconds,
                    last_heartbeat_at, ppe_config_json
                ) VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?)
            """, (
                session_id, camera, location, model,
                now, interval, now, encode(config),
            ))

            self._event(
                conn, session_id, "session_started",
                {"sampling_interval_seconds": interval},
            )

        return self.details(session_id)

    def _interrupt_in_transaction(self, conn, session_id, reason):
        row = self._get(conn, session_id)

        if row["status"] == "stopped":
            return row

        if row["status"] != "interrupted":
            conn.execute("""
                UPDATE monitoring_sessions
                SET status='interrupted'
                WHERE id=?
            """, (session_id,))

            affected = conn.execute("""
                SELECT id FROM incidents
                WHERE monitoring_session_id=?
                  AND episode_state='active'
            """, (session_id,)).fetchall()

            conn.execute("""
                UPDATE incidents
                SET episode_state='interrupted',
                    consecutive_compliant_count=0
                WHERE monitoring_session_id=?
                  AND episode_state='active'
            """, (session_id,))

            self._event(
                conn, session_id, "monitoring_interrupted",
                {"reason": reason},
            )

            for incident in affected:
                self._event(
                    conn, session_id, "episode_interrupted",
                    {"reason": reason},
                    incident["id"],
                )

        return self._get(conn, session_id)

    def interrupt(self, session_id, reason):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._interrupt_in_transaction(
                conn, session_id, reason
            )

    def heartbeat(self, session_id):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._get(conn, session_id)

            if row["status"] == "stopped":
                raise SessionError("Session has already stopped.")

            interval = row["sampling_interval_seconds"]

            # Longer sampling intervals require a longer
            # inactivity allowance.
            analysis_limit = max(90, 2 * interval + 30)

            last_analysis = (
                row["last_successful_analysis_at"]
                or row["started_at"]
            )

            if (
                row["status"] == "running"
                and elapsed_seconds(last_analysis) > analysis_limit
            ):
                row = self._interrupt_in_transaction(
                    conn, session_id, "analysis_timeout"
                )

            conn.execute("""
                UPDATE monitoring_sessions
                SET last_heartbeat_at=?
                WHERE id=?
            """, (utc_now(), session_id))

            return self._get(conn, session_id)

    def update_interval(self, session_id, interval):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._get(conn, session_id)

            if row["status"] == "stopped":
                raise SessionError(
                    "Cannot change a stopped monitoring session."
                )

            old = row["sampling_interval_seconds"]

            if old != interval:
                conn.execute("""
                    UPDATE monitoring_sessions
                    SET sampling_interval_seconds=?
                    WHERE id=?
                """, (interval, session_id))

                self._event(
                    conn, session_id, "interval_changed",
                    {"old": old, "new": interval},
                )

            return self._get(conn, session_id)

    def stop(self, session_id):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._get(conn, session_id)

            if row["status"] == "stopped":
                return row

            now = utc_now()

            conn.execute("""
                UPDATE monitoring_sessions
                SET status='stopped',
                    ended_at=?,
                    last_heartbeat_at=?
                WHERE id=?
            """, (now, now, session_id))

            # Do not treat stopping the camera as evidence
            # that a PPE violation has been corrected.
            conn.execute("""
                UPDATE incidents
                SET episode_state='interrupted',
                    consecutive_compliant_count=0
                WHERE monitoring_session_id=?
                  AND episode_state='active'
            """, (session_id,))

            self._event(
                conn, session_id, "session_stopped",
                {"reason": "operator_stopped"},
            )

            return self._get(conn, session_id)

    def add_event(self, session_id, event_type, details):
        if len(json.dumps(details)) > 1000:
            raise SessionError("Event details are too large.", 400)

        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._get(conn, session_id)

            if row["status"] == "stopped":
                raise SessionError(
                    "Cannot add events to a stopped session."
                )

            self._event(conn, session_id, event_type, details)

        return {"ok": True}

    def details(self, session_id, frame_limit=100):
        with self.store.connect() as conn:
            session = self._get(conn, session_id)

            stats = conn.execute("""
                SELECT
                    COUNT(*) AS attempted_frames,
                    COALESCE(SUM(
                        CASE WHEN overall_status != 'error'
                             THEN 1 ELSE 0 END
                    ), 0) AS analysed_frames,
                    COALESCE(SUM(
                        CASE WHEN overall_status='error'
                             THEN 1 ELSE 0 END
                    ), 0) AS failed_frames,
                    COALESCE(SUM(
                        CASE WHEN overall_status='violation'
                             THEN 1 ELSE 0 END
                    ), 0) AS flagged_frames,
                    COALESCE(SUM(
                        CASE WHEN overall_status='compliant'
                             THEN 1 ELSE 0 END
                    ), 0) AS compliant_frames,
                    COALESCE(SUM(
                        CASE WHEN overall_status IN (
                            'unclear', 'boots_unverified'
                        ) THEN 1 ELSE 0 END
                    ), 0) AS unverified_frames,
                    COALESCE(SUM(
                        CASE WHEN overall_status='no_workers'
                             THEN 1 ELSE 0 END
                    ), 0) AS no_worker_frames,
                    AVG(CASE
                        WHEN overall_status != 'error'
                        THEN processing_seconds END
                    ) AS average_processing_seconds
                FROM analyses
                WHERE monitoring_session_id=?
            """, (session_id,)).fetchone()

            incidents = [
                dict(row) for row in conn.execute("""
                    SELECT * FROM incidents
                    WHERE monitoring_session_id=?
                    ORDER BY id DESC
                """, (session_id,)).fetchall()
            ]

            events = []
            for row in conn.execute("""
                SELECT * FROM session_events
                WHERE monitoring_session_id=?
                ORDER BY id DESC
                LIMIT 500
            """, (session_id,)):
                event = dict(row)
                event["details"] = json.loads(
                    event.pop("details_json") or "{}"
                )
                events.append(event)

            frames = [
                dict(row) for row in conn.execute("""
                    SELECT
                        id, analyzed_at, captured_at,
                        frame_sequence, capture_mode,
                        overall_status, worker_count,
                        helmet_violation, vest_violation,
                        boots_violation, processing_seconds,
                        evidence_url, incident_id, error_text, ppe_config_json
                    FROM analyses
                    WHERE monitoring_session_id=?
                    ORDER BY id DESC
                    LIMIT ?
                """, (session_id, frame_limit)).fetchall()
            ]

        skipped = sum(
            1 for event in events
            if event["event_type"] == "capture_skipped"
        )

        summary = dict(stats)
        summary["average_processing_seconds"] = (
            round(summary["average_processing_seconds"], 2)
            if summary["average_processing_seconds"] is not None
            else None
        )
        summary["episode_count"] = len(incidents)
        summary["skipped_captures_in_recent_events"] = skipped

        return {
            "session": session,
            "statistics": summary,
            "incidents": incidents,
            "events": events,
            "frames": frames,
        }

    def list_sessions(self, limit=50, source="real"):
        with self.store.connect() as conn:
            rows = conn.execute(f"""
                SELECT * FROM monitoring_sessions WHERE {sql_scope(source)}
                ORDER BY started_at DESC
                LIMIT ?
            """, (limit,)).fetchall()

        return {"sessions": [dict(row) for row in rows]}


def install_live_session_routes(app, store, allowed_models):
    sessions = LiveSessions(store)
    router = APIRouter(prefix="/api/live")

    def handle_error(error):
        raise HTTPException(
            status_code=error.status_code,
            detail=str(error),
        ) from error

    @router.post("/sessions")
    def start_monitoring(request: StartSession):
        if request.model not in allowed_models and request.model not in SIMULATION_MODELS:
            raise HTTPException(
                400, detail="Model is not enabled in backend/.env."
            )
        try:
            return sessions.start(
                request.camera,
                request.location,
                request.model,
                request.sampling_interval_seconds,
            )
        except SessionError as error:
            handle_error(error)

    @router.get("/sessions")
    def monitoring_sessions(limit: int = Query(50, ge=1, le=100), source: str = Query("real", pattern="^(real|simulation|all)$")):
        return sessions.list_sessions(limit, source)

    @router.get("/sessions/{session_id}")
    def monitoring_session_details(
        session_id: str,
        frame_limit: int = Query(100, ge=1, le=500),
    ):
        try:
            return sessions.details(session_id, frame_limit)
        except SessionError as error:
            handle_error(error)

    @router.patch("/sessions/{session_id}/settings")
    def change_monitoring_interval(
        session_id: str, request: IntervalChange
    ):
        try:
            return sessions.update_interval(
                session_id, request.sampling_interval_seconds
            )
        except SessionError as error:
            handle_error(error)

    @router.post("/sessions/{session_id}/heartbeat")
    def monitoring_heartbeat(session_id: str):
        try:
            return sessions.heartbeat(session_id)
        except SessionError as error:
            handle_error(error)

    @router.post("/sessions/{session_id}/interrupt")
    def monitoring_interruption(
        session_id: str, request: Interruption
    ):
        try:
            return sessions.interrupt(session_id, request.reason)
        except SessionError as error:
            handle_error(error)

    @router.post("/sessions/{session_id}/events")
    def record_monitoring_event(
        session_id: str, request: MonitoringEvent
    ):
        try:
            return sessions.add_event(
                session_id, request.event_type, request.details
            )
        except SessionError as error:
            handle_error(error)

    @router.post("/sessions/{session_id}/stop")
    def stop_monitoring(session_id: str):
        try:
            return sessions.stop(session_id)
        except SessionError as error:
            handle_error(error)

    app.include_router(router)
