"""Read-only PDF reporting for live PPE monitoring sessions."""

from datetime import datetime, timedelta, timezone
from io import BytesIO
from statistics import median
import json
from xml.sax.saxutils import escape

from fastapi import HTTPException, Response
from pydantic import BaseModel, Field
from reporting import saved_evidence_path
from ppe_config import summary as policy_summary, footwear_label
from evidence_store import available_evidence

SGT = timezone(timedelta(hours=8))
MAX_EVIDENCE = 6


class SessionReportSelection(BaseModel):
    analysis_ids: list[int] = Field(default_factory=list, max_length=6)


def safe(value, limit=250):
    if value is None or str(value).strip() == "":
        return "Not recorded"
    value = str(value).strip()[:limit]
    value = value.encode("latin-1", "replace").decode("latin-1")
    return escape(value)


def sg_time(value):
    if not value:
        return "Not recorded"
    try:
        date = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.astimezone(SGT).strftime("%d %b %Y, %H:%M:%S SGT")
    except (TypeError, ValueError):
        return "Not recorded"


def pretty(value):
    return str(value or "Unknown").replace("_", " ").title()


def readable_event_details(payload):
    """Format recorded event metadata for human-readable reports."""
    if not isinstance(payload, dict):
        return ""

    ppe_names = {
        "helmet": "Safety helmet",
        "vest": "Safety vest",
        "boots": "Protective boots",
    }
    descriptions = []

    for key, value in payload.items():
        if value is None or value == "":
            continue

        if key == "concerns":
            if isinstance(value, (list, tuple)):
                concerns = value
            else:
                raw = str(value).strip()
                if raw.startswith("[") and raw.endswith("]"):
                    raw = raw[1:-1]
                    concerns = [
                        item.strip().strip("'\\\"")
                        for item in raw.split(",")
                    ]
                else:
                    concerns = [raw]

            names = [
                ppe_names.get(str(item).lower(), pretty(item))
                for item in concerns if str(item).strip()
            ]

            if names:
                label = "PPE concern" if len(names) == 1 else "PPE concerns"
                descriptions.append(f"{label}: {', '.join(names)}")

        elif key == "sampling_interval_seconds":
            descriptions.append(f"Sampling interval: {value} seconds")

        elif key == "episode_id":
            descriptions.append(f"Episode ID: {value}")

        elif key == "reason":
            descriptions.append(f"Reason: {pretty(value)}")

        else:
            descriptions.append(f"{pretty(key)}: {value}")

    return "; ".join(descriptions)


def select_recommendations(frames):
    """Recommend varied saved evidence without modifying records."""
    chosen = []
    seen_incidents = set()

    def add(frame):
        if frame and frame["id"] not in chosen and len(chosen) < MAX_EVIDENCE:
            chosen.append(frame["id"])

    flagged = [f for f in frames if f["overall_status"] == "violation"]

    # Represent distinct reported violation episodes first.
    for frame in flagged:
        incident_id = frame.get("incident_id")
        if incident_id and incident_id not in seen_incidents:
            add(frame)
            seen_incidents.add(incident_id)

    # Include differing reported PPE concern combinations.
    seen_patterns = set()
    for frame in flagged:
        pattern = tuple(
            field for field in ("helmet", "vest", "boots")
            if frame.get(field + "_violation") == "yes"
        )
        if pattern not in seen_patterns:
            add(frame)
            seen_patterns.add(pattern)

    # Provide some context where possible.
    add(next((f for f in frames if f["overall_status"]
              in ("unclear", "boots_unverified")), None))
    add(next((f for f in frames if f["overall_status"]
              == "compliant"), None))

    for frame in flagged:
        add(frame)
    for frame in frames:
        add(frame)

    return chosen


def session_data(store, session_id):
    """Query complete saved session data, not just the UI's 500 frames."""
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM monitoring_sessions WHERE id = ?",
            (session_id,),
        ).fetchone()

        if not row:
            raise HTTPException(404, detail="Monitoring session not found.")

        session = dict(row)

        metrics = dict(conn.execute("""
            SELECT
                COUNT(*) AS attempts,
                SUM(CASE WHEN overall_status = 'violation'
                    THEN 1 ELSE 0 END) AS flagged,
                SUM(CASE WHEN overall_status = 'compliant'
                    THEN 1 ELSE 0 END) AS compliant,
                SUM(CASE WHEN overall_status IN
                    ('unclear', 'boots_unverified')
                    THEN 1 ELSE 0 END) AS unverified,
                SUM(CASE WHEN overall_status = 'no_workers'
                    THEN 1 ELSE 0 END) AS no_workers,
                SUM(CASE WHEN overall_status = 'error'
                    THEN 1 ELSE 0 END) AS failed,
                AVG(CASE WHEN overall_status != 'error'
                    THEN processing_seconds END) AS avg_seconds,
                MIN(CASE WHEN overall_status != 'error'
                    THEN processing_seconds END) AS min_seconds,
                MAX(CASE WHEN overall_status != 'error'
                    THEN processing_seconds END) AS max_seconds
            FROM analyses WHERE monitoring_session_id = ?
        """, (session_id,)).fetchone())

        incidents = [
            dict(r) for r in conn.execute("""
                SELECT id, issue, status, severity, episode_id,
                       episode_state, episode_started_at,
                       episode_ended_at, detection_count
                FROM incidents
                WHERE monitoring_session_id = ?
                ORDER BY episode_started_at, id
            """, (session_id,))
        ]

        events = [
            dict(r) for r in conn.execute("""
                SELECT id, event_type, occurred_at,
                       details_json, incident_id
                FROM session_events
                WHERE monitoring_session_id = ?
                ORDER BY id DESC
                LIMIT 200
            """, (session_id,))
        ]

        skipped = conn.execute("""
            SELECT COUNT(*) FROM session_events
            WHERE monitoring_session_id = ?
              AND event_type = 'capture_skipped'
        """, (session_id,)).fetchone()[0]

        frames = [
            dict(r) for r in conn.execute("""
                SELECT id, frame_sequence, captured_at,
                       analyzed_at, overall_status,
                       helmet_violation, vest_violation,
                       boots_violation, worker_count,
                       processing_seconds, incident_id,
                       evidence_url
                FROM analyses
                WHERE monitoring_session_id = ?
                ORDER BY id DESC
            """, (session_id,))
        ]


    successful_times = []
    for frame in frames:
        value = frame.get("processing_seconds")
        if value is None or frame.get("overall_status") == "error":
            continue
        try:
            seconds = float(value)
            if 0 <= seconds < float("inf"):
                successful_times.append(seconds)
        except (ValueError, TypeError):
            continue

    metrics["median_seconds"] = (
        median(successful_times) if successful_times else None
    )
    metrics["median_sample_count"] = len(successful_times)

    return session, metrics, incidents, events, skipped, frames


def render_pdf(session, metrics, incidents, events,
               skipped, selected_frames, evidence_dir):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer,
        Table, TableStyle, Image, KeepTogether, CondPageBreak
    )

    navy = colors.HexColor("#142d3d")
    green = colors.HexColor("#147d54")
    muted = colors.HexColor("#627789")
    pale = colors.HexColor("#f1f7f4")
    border = colors.HexColor("#dbe6e1")

    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name="PPEBrandSession", fontName="Helvetica-Bold",
        fontSize=9, leading=12, textColor=green))
    styles.add(ParagraphStyle(
        name="PPETitleSession", fontName="Helvetica-Bold",
        fontSize=21, leading=26, textColor=navy, spaceAfter=8))
    styles.add(ParagraphStyle(
        name="PPESectionSession", fontName="Helvetica-Bold",
        fontSize=12, leading=16, textColor=navy,
        spaceBefore=17, spaceAfter=8))
    styles.add(ParagraphStyle(
        name="PPEBodySession", fontName="Helvetica",
        fontSize=8.5, leading=12.5, textColor=navy))
    styles.add(ParagraphStyle(
        name="PPESmallSession", fontName="Helvetica",
        fontSize=7.5, leading=10.5, textColor=muted))
    styles.add(ParagraphStyle(
        name="PPEHeadSession", fontName="Helvetica-Bold",
        fontSize=8, leading=11, textColor=navy))

    def p(value, style="PPEBodySession"):
        return Paragraph(str(value), styles[style])

    def section(label):
        # Start a new page when insufficient room remains
        # for the heading and beginning of its content.
        story.append(CondPageBreak(110))
        story.append(p(safe(label), "PPESectionSession"))

    def table(rows, widths, header=False):
        converted = [
            [p(safe(value), "PPEHeadSession" if header and i == 0
               else "PPEBodySession")
             for value in row]
            for i, row in enumerate(rows)
        ]
        t = Table(converted, colWidths=widths,
                  repeatRows=1 if header else 0,
                  hAlign="LEFT")
        commands = [
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 9),
            ("RIGHTPADDING", (0, 0), (-1, -1), 9),
            ("TOPPADDING", (0, 0), (-1, -1), 8),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ("LINEBELOW", (0, 0), (-1, -1), 0.4, border),
        ]
        if header:
            commands.append(("BACKGROUND", (0, 0), (-1, 0), pale))
        t.setStyle(TableStyle(commands))
        return t

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        rightMargin=42, leftMargin=42,
        topMargin=48, bottomMargin=53,
        title=f"PPE Session {session['id']} Summary",
        author="PPE Safety Manager",
    )

    usable = A4[0] - 84
    story = []
    simulated = str(session.get("model") or "").startswith("SIMULATION:")
    outcome_label = "Simulated outcome" if simulated else "Model outcome"

    story.append(p("PPE SAFETY MONITORING", "PPEBrandSession"))
    story.append(p("Simulated Monitoring Session Summary" if simulated else "Monitoring Session Summary", "PPETitleSession"))
    story.append(p(
        f"Session {safe(session['id'])} | "
        f"Generated {safe(sg_time(datetime.now(timezone.utc).isoformat()))}",
        "PPESmallSession"))
    story.append(Spacer(1, 12))

    if simulated:
        story.append(p("SIMULATED SESSION - predefined test results, not AI predictions or verified safety findings.", "PPESmallSession"))
    section("1. Session Overview")
    metadata = [
        ("Session ID", session["id"]),
        ("Camera", session["camera"]),
        ("Location", session["location"]),
        ("Analysis source" if simulated else "AI model", session["model"]),
        ("PPE requirements", policy_summary(session.get("ppe_config_json"))),
        ("Status", pretty(session["status"])),
        ("Sampling interval", str(session["sampling_interval_seconds"]) + " seconds"),
        ("Started", sg_time(session["started_at"])),
        ("Ended", sg_time(session["ended_at"])
         if session["ended_at"] else "Ongoing / not recorded"),
    ]
    story.append(table(metadata, [140, usable - 140]))

    section("2. Simulated workflow results" if simulated else "2. Monitoring Performance")
    attempts = metrics["attempts"] or 0
    flagged = metrics["flagged"] or 0
    compliant = metrics["compliant"] or 0
    unverified = metrics["unverified"] or 0
    no_workers = metrics["no_workers"] or 0
    failed = metrics["failed"] or 0
    avg = metrics["avg_seconds"]
    outcome_rows = [
        ("Saved analysis attempts", str(attempts)),
        ("Simulated PPE violations" if simulated else "Reported PPE violations", str(flagged)),
        ("Simulated compliant" if simulated else "Model-reported compliant", str(compliant)),
        ("Unverified / unclear", str(unverified)),
        ("Simulated no-workers outcome" if simulated else "No workers detected", str(no_workers)),
        ("Failed analyses", str(failed)),
        ("Skipped captures (event log)", str(skipped)),
        ("Average successful processing",
         f"{avg:.2f} seconds" if avg is not None else "Not available"),
        ("Successful processing range",
         f"{metrics['min_seconds']:.2f} - {metrics['max_seconds']:.2f} seconds"
         if metrics["min_seconds"] is not None
         and metrics["max_seconds"] is not None
         else "Not available"),
        ("Median successful processing",
         f"{metrics['median_seconds']:.2f} seconds"
         if metrics["median_seconds"] is not None
         else "Not available"),
        ("Grouped violation episodes", str(len(incidents))),
    ]
    story.append(table(outcome_rows, [220, usable - 220]))
    story.append(Spacer(1, 7))
    story.append(p(
        "Frame counts and processing times describe the simulated workflow, not model accuracy or inference speed." if simulated else
        "Frame counts represent model analysis attempts, not unique workers. "
        "Reported compliance is not a measure of model accuracy. "
        "Sampling interval is the requested capture cadence, not the "
        "time required for AI inference. Processing may take longer "
        "than the configured interval.",
        "PPESmallSession"))

    section("3. Grouped PPE Incidents")
    if incidents:
        rows = [["Incident / Episode", "PPE concern", "Episode / Human review"]]
        for incident in incidents:
            episode = incident.get("episode_id") or "Not recorded"
            state = pretty(incident.get("episode_state"))
            review = incident.get("status") or "Not recorded"
            rows.append([
                f"#{incident['id']} / {episode}",
                incident.get("issue") or "PPE concern",
                f"{state} / {review}",
            ])
        story.append(table(rows, [150, 175, usable - 325], header=True))
        story.append(Spacer(1, 7))
        story.append(p(
            "Episode state describes camera observations. Human review "
            "status is a separate decision and is not automatically resolved.",
            "PPESmallSession"))
    else:
        story.append(p("No grouped PPE violation incidents recorded."))

    section("4. Significant Session Events")
    significant = [
        event for event in events
        if event.get("event_type") not in ("heartbeat",)
    ][:30]

    if significant:
        event_rows = [["Date / Time", "Event", "Details"]]
        for event in reversed(significant):
            detail = ""
            try:
                payload = json.loads(event.get("details_json") or "{}")
                if isinstance(payload, dict):
                    detail = readable_event_details(payload)
            except (ValueError, TypeError):
                detail = "Event recorded"

            if event.get("incident_id"):
                detail = (
                    f"Incident #{event['incident_id']}; " + detail
                )

            event_rows.append([
                sg_time(event["occurred_at"]),
                pretty(event["event_type"]),
                detail[:240] or "—",
            ])
        story.append(table(event_rows, [125, 120, usable - 245], header=True))
        story.append(p(
            "Up to 30 recent non-heartbeat events are shown. "
            "The complete event history remains in the database.",
            "PPESmallSession"))
    else:
        story.append(p("No significant events were recorded."))

    section("5. Selected Evidence Appendix")
    story.append(p(
        f"{len(selected_frames)} saved webcam frame(s) selected for this report.",
        "PPESmallSession"))
    story.append(Spacer(1, 8))

    for frame in selected_frames:
        path = saved_evidence_path(frame.get("evidence_url"), evidence_dir)
        if path is None:
            continue

        label = (
            f"Frame #{frame.get('frame_sequence') or frame['id']} | "
            f"{sg_time(frame.get('captured_at') or frame.get('analyzed_at'))}"
        )

        from PIL import Image as PILImage
        with PILImage.open(path) as source:
            width, height = source.size

        scale = min(220 / width, 145 / height)
        picture = Image(str(path),
                        width=width * scale,
                        height=height * scale)

        concerns = [
            (footwear_label(session.get("ppe_config_json")) if name == "boots" else name.title()) for name in ("helmet", "vest", "boots")
            if frame.get(name + "_violation") == "yes"
        ]

        assessment = (
            f"{outcome_label}: {pretty(frame['overall_status'])}. "
            f"Reported missing PPE: {', '.join(concerns) if concerns else 'None definite'}. "
            f"Incident: #{frame['incident_id']}"
            if frame.get("incident_id")
            else f"{outcome_label}: {pretty(frame['overall_status'])}. "
                 f"Reported missing PPE: {', '.join(concerns) if concerns else 'None definite'}."
        )

        evidence_row = Table([
            [
                picture,
                [
                    p(safe(label), "PPEHeadSession"),
                    Spacer(1, 8),
                    p(safe(assessment)),
                    Spacer(1, 6),
                    p("Saved simulated assessment, not actual image recognition or evidence of compliance." if simulated else "Saved AI assessment, not verified evidence of compliance.",
                      "PPESmallSession"),
                ],
            ],
        ], colWidths=[235, usable - 235])
        evidence_row.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 12),
        ]))
        story.append(KeepTogether([evidence_row, Spacer(1, 8)]))

    if not selected_frames:
        story.append(p(
            "No image evidence was selected. This report contains the "
            "saved session metadata, performance and event history."
        ))

    section("6. Interpretation and Limitations")
    story.append(p(
        "All PPE classifications in this report are predefined test results. Human review actions are workflow tests, not verified safety findings. Processing times are not AI inference benchmarks." if simulated else
        "All PPE classifications are AI-generated observations requiring "
        "human verification. Unclear observations and camera interruptions "
        "must not be interpreted as evidence of compliance. "
        "Apparent footwear cannot establish safety certification. "
        "A completed observation episode does not automatically resolve "
        "the associated incident. This document is a point-in-time "
        "snapshot of the saved monitoring session."
    ))

    def footer(canvas, document):
        canvas.setStrokeColor(border)
        canvas.line(42, 35, A4[0] - 42, 35)
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(muted)
        canvas.drawString(
            42, 23,
            f"{'SIMULATION | ' if simulated else ''}PPE Monitoring | Session {session['id'][:45]}"
        )
        canvas.drawRightString(
            A4[0] - 42, 23,
            f"Page {document.page}"
        )

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()


def install_session_report_routes(app, store, evidence_dir):


    @app.get("/api/live/sessions/{session_id}/processing-metrics")
    def session_processing_metrics(session_id: str):
        _, metrics, _, _, _, _ = session_data(store, session_id)
        return {
            "median_processing_seconds": metrics["median_seconds"],
            "successful_samples": metrics["median_sample_count"],
        }

    @app.get("/api/live/sessions/{session_id}/report-options")
    def session_report_options(session_id: str):
        session, _, _, _, _, frames = session_data(store, session_id)
        available = [
            frame for frame in frames
            if available_evidence(frame.get("evidence_url"), evidence_dir)
        ]
        recent = available[:250]
        return {
            "session_id": session["id"],
            "availableFrames": recent,
            "recommendedIds": select_recommendations(recent),
            "maxFrames": MAX_EVIDENCE,
            "totalEvidence": len(available),
            "shownEvidence": len(recent),
        }

    @app.post("/api/live/sessions/{session_id}/summary-report")
    def session_summary_report(session_id: str,
                               request: SessionReportSelection):
        session, metrics, incidents, events, skipped, frames = (
            session_data(store, session_id)
        )

        ids = request.analysis_ids
        if len(set(ids)) != len(ids):
            raise HTTPException(
                400, detail="Selected frame IDs must be unique."
            )

        indexed = {frame["id"]: frame for frame in frames}
        selected = []
        for analysis_id in ids:
            frame = indexed.get(analysis_id)
            if frame is None:
                raise HTTPException(
                    400, detail="A frame does not belong to this session."
                )
            if not available_evidence(frame.get("evidence_url"), evidence_dir):
                raise HTTPException(
                    400, detail="Selected evidence is unavailable."
                )
            selected.append(frame)

        selected.sort(key=lambda frame:
                      (frame.get("captured_at") or "", frame["id"]))

        try:
            pdf = render_pdf(
                session, metrics, incidents, events,
                skipped, selected, evidence_dir
            )
        except ImportError:
            raise HTTPException(
                503, detail="ReportLab is not installed."
            ) from None

        return Response(
            content=pdf,
            media_type="application/pdf",
            headers={
                "Content-Disposition":
                    f'attachment; filename="PPE_Session_{session_id}_Summary.pdf"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
