"""Qwen live frames and episode-based PPE incident grouping."""

import base64
from datetime import datetime, timezone
import json
from threading import Lock
import time
from uuid import uuid4

import httpx
from fastapi import APIRouter, File, Form, HTTPException, UploadFile

from live_sessions import SessionError
from storage import issue_for_result, utc_now
from ppe_config import build_prompt, classify, decode, footwear_label
from simulation import MODELS as SIMULATION_MODELS, is_simulation, response as simulation_response


# One simultaneous live Qwen request per FastAPI process.
# No waiting queue is created by this module.
LIVE_INFERENCE_LOCK = Lock()
CLOSED_REVIEWS = {"Resolved", "Dismissed", "Archived"}


def merge_flag(old, new):
    if "yes" in (old, new):
        return "yes"
    if "unclear" in (old, new):
        return "unclear"
    return "no" if "no" in (old, new) else ("not_assessed" if "not_assessed" in (old, new) else None)


def event(conn, session_id, kind, details=None, incident_id=None):
    conn.execute("""
        INSERT INTO session_events (
            monitoring_session_id, event_type,
            occurred_at, details_json, incident_id
        ) VALUES (?, ?, ?, ?, ?)
    """, (
        session_id, kind, utc_now(),
        json.dumps(details or {}, ensure_ascii=False),
        incident_id,
    ))


def parse_capture_time(value):
    if not value:
        return utc_now()

    try:
        value = value.strip().replace("Z", "+00:00")
        captured = datetime.fromisoformat(value)
        if captured.tzinfo is None:
            raise ValueError("Timezone required")
        return captured.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError):
        raise HTTPException(
            400,
            detail="captured_at must be an ISO timestamp with timezone.",
        ) from None


class LiveFrameStore:
    """Transactional frame storage and episode state machine."""

    def __init__(self, store):
        self.store = store

    @staticmethod
    def _session(conn, session_id):
        row = conn.execute("""
            SELECT * FROM monitoring_sessions WHERE id=?
        """, (session_id,)).fetchone()

        if row is None:
            raise SessionError("Monitoring session not found.", 404)

        return dict(row)

    def session(self, session_id):
        with self.store.connect() as conn:
            return self._session(conn, session_id)

    def record(self, session_id, result, captured_at,
               capture_mode="automatic"):
        now = result.get("analyzed_at") or utc_now()
        overall = result["overall_status"]

        definite_violation = (
            overall == "violation"
            and int(result.get("worker_count") or 0) > 0
            and any(
                result.get(f"{part}_violation") == "yes"
                for part in ("helmet", "vest", "boots")
            )
        )

        if overall == "violation" and not definite_violation:
            raise ValueError(
                "A violation requires a worker and a definite missing PPE item."
            )

        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            session = self._session(conn, session_id)

            if session["status"] == "stopped":
                raise SessionError(
                    "This monitoring session has stopped.", 409
                )

            # A successful Qwen result proves that AI assessment
            # has resumed, but not that the PPE concern was resolved.
            if overall != "error":
                if session["status"] == "interrupted":
                    event(
                        conn, session_id, "monitoring_restored",
                        {"reason": "successful_analysis"},
                    )

                conn.execute("""
                    UPDATE monitoring_sessions
                    SET status='running',
                        last_successful_analysis_at=?,
                        last_heartbeat_at=?
                    WHERE id=?
                """, (now, now, session_id))

            sequence = conn.execute("""
                SELECT COALESCE(MAX(frame_sequence), 0) + 1
                FROM analyses
                WHERE monitoring_session_id=?
            """, (session_id,)).fetchone()[0]

            previous = conn.execute("""
                SELECT * FROM incidents
                WHERE monitoring_session_id=?
                  AND episode_state IN ('active', 'interrupted')
                ORDER BY id DESC
                LIMIT 1
            """, (session_id,)).fetchone()

            incident_id = None
            episode_id = None
            action = "none"

            # A closed human review must not silently absorb
            # another definite violation.
            if (
                previous is not None
                and definite_violation
                and previous["status"] in CLOSED_REVIEWS
            ):
                conn.execute("""
                    UPDATE incidents
                    SET episode_state='ended',
                        episode_ended_at=?,
                        consecutive_compliant_count=0
                    WHERE id=?
                """, (now, previous["id"]))

                event(
                    conn, session_id, "episode_ended",
                    {"reason": "new_violation_after_closed_review"},
                    previous["id"],
                )
                previous = None

            if definite_violation and previous is None:
                issue_key, _, status, severity = issue_for_result(
                    result
                )
                flagged = [
                    name for name in ("helmet", "vest", "boots")
                    if result.get(f"{name}_violation") == "yes"
                ]
                issue = "Live PPE concerns: " + ", ".join(footwear_label(session.get("ppe_config_json")) if name == "boots" else name for name in flagged)
                episode_id = "E-" + uuid4().hex[:12]

                cursor = conn.execute("""
                    INSERT INTO incidents (
                        issue_key, issue, status, severity,
                        location, camera, source, model,
                        worker_count, helmet_violation,
                        vest_violation, boots_violation,
                        processing_seconds, evidence_url,
                        created_at, last_seen_at, detection_count,
                        monitoring_session_id, episode_id,
                        episode_state, episode_started_at,
                        episode_last_flagged_at,
                        consecutive_compliant_count, origin_type
                    ) VALUES (
                        :issue_key, :issue, :status, :severity,
                        :location, :camera, :source, :model,
                        :workers, :helmet, :vest, :boots,
                        :duration, :evidence,
                        :now, :now, 1,
                        :session_id, :episode_id,
                        'active', :now, :now, 0, 'live'
                    )
                """, {
                    "issue_key": issue_key,
                    "issue": issue,
                    "status": status,
                    "severity": severity,
                    "location": session["location"],
                    "camera": session["camera"],
                    "model": session["model"],
                    "source": "Simulation" if is_simulation(session["model"]) else "Ollama",
                    "workers": result.get("worker_count", 0),
                    "helmet": result.get("helmet_violation"),
                    "vest": result.get("vest_violation"),
                    "boots": result.get("boots_violation"),
                    "duration": result.get("processing_seconds"),
                    "evidence": result.get("evidence_url"),
                    "now": now,
                    "session_id": session_id,
                    "episode_id": episode_id,
                })

                incident_id = cursor.lastrowid
                conn.execute("UPDATE incidents SET ppe_config_json=? WHERE id=?", (session.get("ppe_config_json"), incident_id))
                action = "created"

                conn.execute("""
                    INSERT INTO notifications (
                        incident_id, is_read, created_at
                    ) VALUES (?, 0, ?)
                """, (incident_id, now))

                event(
                    conn, session_id, "episode_started",
                    {"episode_id": episode_id, "concerns": flagged},
                    incident_id,
                )

            elif definite_violation and previous is not None:
                incident_id = previous["id"]
                episode_id = previous["episode_id"]
                action = "grouped"

                flags = {
                    name: merge_flag(
                        previous[f"{name}_violation"],
                        result.get(f"{name}_violation"),
                    )
                    for name in ("helmet", "vest", "boots")
                }

                issue_key, _, _, severity = issue_for_result({
                    "overall_status": "violation",
                    **{
                        f"{name}_violation": value
                        for name, value in flags.items()
                    },
                })

                concerns = [
                    name for name, value in flags.items()
                    if value == "yes"
                ]

                conn.execute("""
                    UPDATE incidents
                    SET issue_key=?, issue=?, severity=?,
                        last_seen_at=?,
                        episode_last_flagged_at=?,
                        episode_state='active',
                        consecutive_compliant_count=0,
                        detection_count=detection_count+1,
                        helmet_violation=?, vest_violation=?,
                        boots_violation=?, worker_count=?,
                        processing_seconds=?, evidence_url=?
                    WHERE id=?
                """, (
                    issue_key,
                    "Live PPE concerns: " + ", ".join(footwear_label(session.get("ppe_config_json")) if name == "boots" else name for name in concerns),
                    severity, now, now,
                    flags["helmet"], flags["vest"], flags["boots"],
                    result.get("worker_count"),
                    result.get("processing_seconds"),
                    result.get("evidence_url"),
                    incident_id,
                ))

                newly_detected = [
                    name for name in concerns
                    if previous[f"{name}_violation"] != "yes"
                ]

                if newly_detected:
                    event(
                        conn, session_id, "episode_updated",
                        {"new_concerns": newly_detected},
                        incident_id,
                    )

                if previous["episode_state"] == "interrupted":
                    event(
                        conn, session_id, "episode_resumed",
                        {"reason": "violation_detected"},
                        incident_id,
                    )

            elif previous is not None:
                incident_id = previous["id"]
                episode_id = previous["episode_id"]
                action = "linked"

                if overall == "compliant":
                    count = (
                        previous["consecutive_compliant_count"] + 1
                    )

                    if count >= 2:
                        conn.execute("""
                            UPDATE incidents
                            SET episode_state='ended',
                                episode_ended_at=?,
                                consecutive_compliant_count=2
                            WHERE id=?
                        """, (now, incident_id))

                        action = "episode_ended"

                        event(
                            conn, session_id, "episode_ended",
                            {"reason": "two_compliant_assessments"},
                            incident_id,
                        )
                    else:
                        # If previously interrupted, one clear
                        # frame isn't sufficient to end uncertainty.
                        conn.execute("""
                            UPDATE incidents
                            SET consecutive_compliant_count=1
                            WHERE id=?
                        """, (incident_id,))

                else:
                    # Unclear, no workers, boots unverified and
                    # errors all break the consecutive-clear run.
                    conn.execute("""
                        UPDATE incidents
                        SET consecutive_compliant_count=0
                        WHERE id=?
                    """, (incident_id,))

            # Every attempted frame is stored, including uncertainty,
            # no-worker observations and inference errors.
            cursor = conn.execute("""
                INSERT INTO analyses (
                    analyzed_at, model, overall_status,
                    helmet_violation, vest_violation,
                    boots_violation, worker_count,
                    processing_seconds, location, camera,
                    source_type, evidence_url,
                    review_unclear_boots, incident_id,
                    error_text, result_json,
                    monitoring_session_id, captured_at,
                    capture_mode, frame_sequence
                ) VALUES (
                    :now, :model, :overall,
                    :helmet, :vest, :boots, :workers,
                    :duration, :location, :camera,
                    'live_frame', :evidence,
                    :review_boots, :incident_id,
                    :error_text, :result_json,
                    :session_id, :captured_at,
                    :mode, :sequence
                )
            """, {
                "now": now,
                "model": session["model"],
                "overall": overall,
                "helmet": result.get("helmet_violation"),
                "vest": result.get("vest_violation"),
                "boots": result.get("boots_violation"),
                "workers": result.get("worker_count", 0),
                "duration": result.get("processing_seconds"),
                "location": session["location"],
                "camera": session["camera"],
                "evidence": result.get("evidence_url"),
                "review_boots": int(bool(
                    result.get("review_unclear_boots")
                )),
                "incident_id": incident_id,
                "error_text": result.get("error_text"),
                "result_json": json.dumps(
                    result, ensure_ascii=False
                ),
                "session_id": session_id,
                "captured_at": captured_at,
                "mode": capture_mode,
                "sequence": sequence,
            })

            conn.execute("UPDATE analyses SET ppe_config_json=? WHERE id=?", (session.get("ppe_config_json"), cursor.lastrowid))
            if incident_id is not None:
                episode_state = conn.execute("""
                    SELECT episode_state FROM incidents WHERE id=?
                """, (incident_id,)).fetchone()[0]
            else:
                episode_state = None

            return {
                "analysis_id": cursor.lastrowid,
                "incident_id": incident_id,
                "episode_id": episode_id,
                "episode_state": episode_state,
                "incident_action": action,
                "frame_sequence": sequence,
                "monitoring_session_id": session_id,
            }


def install_live_frame_routes(
    app, store, allowed_models, ollama_url, timeout,
    prompt, normalise_image, extract_response,
    validated_overall_status, evidence_dir, evidence_store=None,
):
    live_store = LiveFrameStore(store)
    router = APIRouter(prefix="/api/live")

    @router.post("/sessions/{session_id}/frames")
    def analyze_live_frame(
        session_id: str,
        file: UploadFile = File(...),
        capture_mode: str = Form("automatic"),
        captured_at: str = Form(""),
    ):
        if capture_mode not in {"automatic", "manual"}:
            raise HTTPException(400, "Invalid capture mode.")

        captured = parse_capture_time(captured_at)

        try:
            session = live_store.session(session_id)
        except SessionError as error:
            raise HTTPException(
                error.status_code, str(error)
            ) from error

        if session["status"] == "stopped":
            raise HTTPException(409, "Monitoring session has stopped.")
        config = decode(session.get("ppe_config_json"))
        if config is None:
            raise HTTPException(409, "This session has no recorded PPE configuration. Stop it and start a new session.")

        simulated = session["model"] in SIMULATION_MODELS
        if not simulated and session["model"] not in allowed_models:
            raise HTTPException(400, "Session model is not enabled.")

        if not simulated and not ollama_url:
            raise HTTPException(503, "Ollama is not configured.")

        if not LIVE_INFERENCE_LOCK.acquire(blocking=False):
            raise HTTPException(
                409, "Qwen is busy. Capture was not queued."
            )

        try:
            if file.content_type not in (
                "image/jpeg", "image/png", "image/webp"
            ):
                raise HTTPException(
                    415, "Upload a JPEG, PNG or WebP frame."
                )

            contents = file.file.read(8 * 1024 * 1024 + 1)

            if len(contents) > 8 * 1024 * 1024:
                raise HTTPException(413, "Frame exceeds 8 MB.")

            if not contents:
                raise HTTPException(400, "Frame is empty.")

            try:
                image_bytes = normalise_image(contents)
            except ValueError as error:
                raise HTTPException(
                    400, str(error)
                ) from error

            started = time.monotonic()

            def record_failure(message, status_code):
                failure = {
                    "model": session["model"],
                    "ppe_config": config,
                    "overall_status": "error",
                    "worker_count": 0,
                    "processing_seconds": round(
                        time.monotonic() - started, 2
                    ),
                    "analyzed_at": utc_now(),
                    "error_text": message[:500],
                    "evidence_url": None,
                }
                try:
                    live_store.record(
                        session_id, failure, captured,
                        capture_mode,
                    )
                except SessionError as error:
                    raise HTTPException(
                        error.status_code, str(error)
                    ) from error

                raise HTTPException(status_code, message)

            try:
                if simulated:
                    with store.connect() as conn:
                        frame_index = conn.execute("SELECT COUNT(*) FROM analyses WHERE monitoring_session_id=?", (session_id,)).fetchone()[0]
                    parsed = extract_response(simulation_response(session["model"], frame_index))
                else:
                    request_json = {
                        "model": session["model"],
                        "messages": [{
                            "role": "user",
                            "content": build_prompt(config),
                            "images": [
                                base64.b64encode(
                                    image_bytes
                                ).decode("ascii")
                            ],
                        }],
                        "stream": False,
                        "format": "json",
                        "options": {"temperature": 0},
                    }

                    with httpx.Client(
                        timeout=timeout, trust_env=False
                    ) as client:
                        response = client.post(
                            f"{ollama_url}/api/chat",
                            json=request_json,
                        )
                        response.raise_for_status()
                        body = response.json()

                    parsed = extract_response(
                        body.get("message", {}).get("content", "")
                    )

            except httpx.TimeoutException:
                record_failure(
                    "Qwen inference timed out.", 504
                )
            except httpx.HTTPStatusError as error:
                record_failure(
                    f"Ollama returned HTTP "
                    f"{error.response.status_code}.", 502
                )
            except (httpx.RequestError, httpx.InvalidURL):
                record_failure(
                    "Cannot connect to Ollama.", 502
                )
            except (ValueError, KeyError, TypeError, AttributeError):
                record_failure(
                    "Qwen returned an invalid PPE response.", 502
                )

            duration = round(
                time.monotonic() - started, 2
            )

            overall, warnings, fields, workers = classify(parsed, config, validated_overall_status)

            # For live monitoring, contradictory reports of
            # missing PPE need verification, not an automatic
            # definite violation episode.
            if any(
                "image-level result reports a violation"
                in warning
                for warning in warnings
            ):
                overall = "unclear"

            filename = f"{uuid4().hex}.jpg"
            evidence_path = evidence_dir / filename
            if evidence_store:
                evidence_store.save(filename, image_bytes)
            else:
                evidence_path.write_bytes(image_bytes)

            result = {
                "model": session["model"],
                "simulated": simulated,
                "overall_status": overall,
                **fields,
                "ppe_config": config,
                "worker_count": parsed.worker_count,
                "workers": workers,
                "validation_warnings": warnings,
                "review_unclear_boots": False,
                "processing_seconds": duration,
                "analyzed_at": utc_now(),
                "evidence_url": f"/api/evidence/{filename}",
                "location": session["location"],
                "camera": session["camera"],
            }

            try:
                record = live_store.record(
                    session_id, result,
                    captured, capture_mode,
                )
            except BaseException:
                if evidence_store:
                    evidence_store.delete(filename)
                else:
                    evidence_path.unlink(missing_ok=True)
                raise

            return {**result, **record}

        except SessionError as error:
            raise HTTPException(
                error.status_code, str(error)
            ) from error
        finally:
            LIVE_INFERENCE_LOCK.release()

    app.include_router(router)
