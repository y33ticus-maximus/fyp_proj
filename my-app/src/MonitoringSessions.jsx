import { useEffect, useMemo, useState } from "react";
import "./MonitoringSessions.css";
import SessionReportPreview from "./SessionReportPreview";

async function api(path) {
  const response = await fetch(path);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(typeof data.detail === "string"
      ? data.detail : `API error ${response.status}`);
  }
  return data;
}

function time(value, full = true) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return new Intl.DateTimeFormat("en-SG", {
    timeZone: "Asia/Singapore",
    ...(full ? { day: "numeric", month: "short", year: "numeric" } : {}),
    hour: "2-digit", minute: "2-digit", second: "2-digit",
    hour12: false,
  }).format(date);
}

function title(value) {
  return String(value || "Unknown")
    .replaceAll("_", " ")
    .replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function duration(value) {
  if (value == null || !Number.isFinite(Number(value))) return "—";
  return `${Number(value).toFixed(2)}s`;
}

function statusLabel(value) {
  return {
    running: "Active",
    interrupted: "Interrupted / Unverified",
    stopped: "Completed",
    active: "Active",
    ended: "Ended",
  }[value] || title(value);
}

function SessionBadge({ status }) {
  return <span className={`ppe-ms-badge ${status || "unknown"}`}>
    {statusLabel(status)}
  </span>;
}

const METRIC_TONES = {
  "Frames analysed": "blue",
  "Flagged frames": "red",
  "Compliant frames": "green",
  "Unverified frames": "amber",
  "Failed analyses": "rose",
  "Violation episodes": "orange",
  "Skipped captures": "slate",
  "Average processing": "teal",
  "Median processing": "purple",
};

const METRIC_PATHS = {
  "Frames analysed": [
    "M3 8h18v12H3z",
    "M8 8l1.5-3h5L16 8",
    "M12 10a3 3 0 1 0 0 6a3 3 0 0 0 0-6z",
  ],
  "Flagged frames": [
    "M4 21V4",
    "M4 5c5-4 9 4 16 0v10c-7 4-11-4-16 0",
  ],
  "Compliant frames": [
    "M20 7L10 17l-5-5",
  ],
  "Unverified frames": [
    "M12 3L2 21h20L12 3z",
    "M12 9v5",
    "M12 18h.01",
  ],
  "Failed analyses": [
    "M12 2a10 10 0 1 0 0 20a10 10 0 0 0 0-20z",
    "M9 9l6 6",
    "M15 9l-6 6",
  ],
  "Violation episodes": [
    "M12 3l9 5-9 5-9-5 9-5z",
    "M3 12l9 5 9-5",
    "M3 16l9 5 9-5",
  ],
  "Skipped captures": [
    "M3 5l8 7-8 7V5z",
    "M12 5l8 7-8 7V5z",
  ],
  "Average processing": [
    "M12 2a10 10 0 1 0 0 20a10 10 0 0 0 0-20z",
    "M12 6v6l4 3",
  ],
  "Median processing": [
    "M4 19v-5",
    "M8 19V9",
    "M12 19V5",
    "M16 19V9",
    "M20 19v-5",
    "M2 21h20",
  ],
};

function MetricIcon({ label }) {
  return <svg viewBox="0 0 24 24" fill="none"
    stroke="currentColor" strokeWidth="1.8"
    strokeLinecap="round" strokeLinejoin="round"
    aria-hidden="true">
    {(METRIC_PATHS[label] || METRIC_PATHS["Frames analysed"])
      .map((path, index) => <path d={path} key={index} />)}
  </svg>;
}

function Stat({ label, value, note }) {
  const tone = METRIC_TONES[label] || "slate";

  return <div className={`ppe-ms-stat ppe-ms-tone-${tone}`}>
    <div className="ppe-ms-stat-head">
      <span className="ppe-ms-stat-label">{label}</span>
      <span className="ppe-ms-icon-chip">
        <MetricIcon label={label} />
      </span>
    </div>
    <strong>{value ?? "\u2014"}</strong>
    {note && <small>{note}</small>}
  </div>;
}

function SavedFrameImage({ url }) {
  const [failed, setFailed] = useState(false);
  useEffect(() => setFailed(false), [url]);

  if (!url || failed) {
    return <div className="ppe-ms-no-image">
      No saved evidence image available for this frame.
    </div>;
  }
  return <img className="ppe-ms-evidence" src={url}
    alt="Saved monitoring frame evidence"
    onError={() => setFailed(true)} />;
}

function ppeLabel(value) {
  if (value === "yes") return "Missing / flagged";
  if (value === "no") return "No violation detected";
  return "Unclear";
}

function eventDescription(event) {
  const details = event.details || {};
  if (!details || typeof details !== "object") return "";
  return Object.entries(details)
    .filter(([, value]) => value != null && value !== "")
    .map(([key, value]) =>
      `${title(key)}: ${typeof value === "object"
        ? JSON.stringify(value) : String(value)}`)
    .join(" · ");
}

export default function MonitoringSessions({
  initialSessionId = null,
  onOpenIncident,
  onOpenLive,
}) {
  const [selectedId, setSelectedId] = useState(initialSessionId || "");
  const [reportOpen, setReportOpen] = useState(false);
  const [sessions, setSessions] = useState([]);
  const [summaries, setSummaries] = useState({});
  const [details, setDetails] = useState(null);
  const [medianSeconds, setMedianSeconds] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [refreshKey, setRefreshKey] = useState(0);

  const [statusFilter, setStatusFilter] = useState("all");
  const [search, setSearch] = useState("");
  const [frameFilter, setFrameFilter] = useState("all");
  const [frameOrder, setFrameOrder] = useState("newest");
  const [activityTab, setActivityTab] = useState("events");
  const [selectedFrameId, setSelectedFrameId] = useState(null);
  const [eventLimit, setEventLimit] = useState(20);

  useEffect(() => {
    setSelectedId(initialSessionId || "");
  }, [initialSessionId]);

  // Sessions list: refresh from SQLite every 30 seconds.
  useEffect(() => {
    if (selectedId) return undefined;
    let cancelled = false;
    let refreshing = false;

    async function loadSessions() {
      if (refreshing || document.hidden) return;
      refreshing = true;

      try {
        const data = await api("/api/live/sessions");
        if (cancelled) return;
        const list = Array.isArray(data.sessions) ? data.sessions
          : Array.isArray(data) ? data : [];

        list.sort((a, b) =>
          (Date.parse(b.started_at || "") || 0)
          - (Date.parse(a.started_at || "") || 0));

        setSessions(list);
        setError("");
        setLoading(false);

        // The list API supplies session metadata, not per-session
        // performance totals. Preload lightweight summaries for
        // the 25 most recent sessions in small batches.
        for (let i = 0; i < Math.min(list.length, 25); i += 4) {
          const batch = list.slice(i, i + 4);
          const results = await Promise.allSettled(
            batch.map((session) => api(
              `/api/live/sessions/${encodeURIComponent(session.id)}?frame_limit=1`
            ))
          );
          if (cancelled) return;

          setSummaries((previous) => {
            const next = { ...previous };
            results.forEach((result, index) => {
              if (result.status === "fulfilled") {
                next[batch[index].id] = result.value.statistics || {};
              }
            });
            return next;
          });
        }
      } catch (err) {
        if (!cancelled) {
          setError(`Could not load monitoring sessions: ${err.message}`);
          setLoading(false);
        }
      } finally {
        refreshing = false;
      }
    }

    setLoading(true);
    void loadSessions();
    const timer = setInterval(loadSessions, 30000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [selectedId, refreshKey]);

  // Individual session: get the latest 500 saved frame records,
  // along with the saved incidents and event log.
  useEffect(() => {
    if (!selectedId) return undefined;
    let cancelled = false;
    let refreshing = false;

    async function loadDetails() {
      if (refreshing || document.hidden) return;
      refreshing = true;
      try {
        const data = await api(
          `/api/live/sessions/${encodeURIComponent(selectedId)}?frame_limit=500`
        );
        if (!cancelled) {
          setDetails(data);
          setError("");
          setLoading(false);
        }
      } catch (err) {
        if (!cancelled) {
          setError(`Could not load session details: ${err.message}`);
          setLoading(false);
        }
      } finally {
        refreshing = false;
      }
    }

    setDetails(null);
    setLoading(true);
    void loadDetails();
    const timer = setInterval(loadDetails, 15000);

    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [selectedId, refreshKey]);

  // Median is computed from all saved successful analyses,
  // not only the latest 500 frames in the viewer.
  useEffect(() => {
    if (!selectedId) {
      setMedianSeconds(null);
      return undefined;
    }

    let cancelled = false;

    async function loadMedian() {
      try {
        const result = await api(
          `/api/live/sessions/${
            encodeURIComponent(selectedId)
          }/processing-metrics`
        );
        if (!cancelled) {
          setMedianSeconds(result.median_processing_seconds);
        }
      } catch (err) {
        if (!cancelled) {
          setMedianSeconds(null);
          console.warn("Median processing unavailable:", err);
        }
      }
    }

    void loadMedian();

    const timer = setInterval(() => {
      if (!document.hidden) void loadMedian();
    }, 30000);

    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [selectedId, refreshKey]);

  const visibleSessions = useMemo(() => sessions.filter((session) => {
    if (statusFilter === "active" &&
        !["running", "interrupted"].includes(session.status)) return false;
    if (statusFilter === "stopped" && session.status !== "stopped") return false;

    const term = search.trim().toLowerCase();
    return !term || [
      session.id, session.camera, session.location, session.model,
    ].some((value) => String(value || "").toLowerCase().includes(term));
  }), [sessions, statusFilter, search]);

  const frames = details?.frames || [];
  const filteredFrames = useMemo(() => frames
    .filter((frame) => {
      if (frameFilter === "all") return true;
      if (frameFilter === "unverified") {
        return ["unclear", "boots_unverified", "no_workers", "error"]
          .includes(frame.overall_status);
      }
      return frame.overall_status === frameFilter;
    })
    .slice()
    .sort((a, b) => frameOrder === "newest"
      ? Number(b.frame_sequence || b.id) - Number(a.frame_sequence || a.id)
      : Number(a.frame_sequence || a.id) - Number(b.frame_sequence || b.id)),
    [frames, frameFilter, frameOrder]);

  const pickedFrame = filteredFrames.find(
    (frame) => frame.id === selectedFrameId
  ) || filteredFrames[0] || null;

  function openDetails(id) {
    setReportOpen(false);
    setSelectedId(id);
    setFrameFilter("all");
    setFrameOrder("newest");
    setSelectedFrameId(null);
    setEventLimit(20);
    setError("");
  }

  const session = details?.session;
  const statistics = details?.statistics || {};
  const incidents = details?.incidents || [];
  const events = details?.events || [];
  const activeSessions = sessions.filter(
    (item) => ["running", "interrupted"].includes(item.status)
  ).length;

  return <section className="ppe-ms-page">
    <div className="ppe-ms-heading">
      <div>
        <p className="eyebrow">LIVE MONITORING RECORDS</p>
        <h2>{selectedId ? "Session Details" : "Monitoring Sessions"}</h2>
        <p className="muted">
          {selectedId
            ? "Inspect saved activity, PPE incidents and frame evidence."
            : "Review active and completed camera monitoring runs."}
        </p>
      </div>
      <div className="ppe-ms-heading-actions">
        <button type="button" className="outline-button"
          onClick={() => setRefreshKey((key) => key + 1)}>
          Refresh
        </button>
        <button type="button" onClick={onOpenLive}>Live Camera</button>
      </div>
    </div>

    {error && <div className="ppe-ms-error" role="alert">{error}</div>}

    {!selectedId ? <>
      <div className="ppe-ms-metrics">
        <Stat label="Total sessions" value={sessions.length} />
        <Stat label="Active / interrupted" value={activeSessions} />
        <Stat label="Completed" value={
          sessions.filter((item) => item.status === "stopped").length
        } />
      </div>

      <section className="panel ppe-ms-panel">
        <div className="ppe-ms-toolbar">
          <input type="search" aria-label="Search monitoring sessions"
            placeholder="Search session ID, camera, location or model"
            value={search} onChange={(e) => setSearch(e.target.value)} />
          <select aria-label="Filter session status"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}>
            <option value="all">All sessions</option>
            <option value="active">Active / Interrupted</option>
            <option value="stopped">Completed</option>
          </select>
        </div>

        {loading && <p className="muted">Loading sessions...</p>}
        {!loading && !visibleSessions.length && (
          <p className="ppe-ms-empty">No monitoring sessions match these filters.</p>
        )}

        <div className="ppe-ms-list">
          {visibleSessions.map((item) => {
            const stats = summaries[item.id];
            return <article className="ppe-ms-session" key={item.id}>
              <div className="ppe-ms-session-head">
                <div>
                  <strong>{item.camera || "Unnamed camera"}</strong>
                  <small>{item.location || "Unspecified location"}</small>
                </div>
                <SessionBadge status={item.status} />
              </div>

              <div className="ppe-ms-meta">
                <span><b>Session</b> {item.id}</span>
                <span><b>Started</b> {time(item.started_at)}</span>
                <span><b>Ended</b> {
                  item.ended_at ? time(item.ended_at) : "Ongoing"
                }</span>
                <span><b>Sampling</b> {
                  item.sampling_interval_seconds
                }s</span>
                <span><b>Model</b> {item.model || "—"}</span>
              </div>

              <div className="ppe-ms-session-bottom">
                <div className="ppe-ms-session-counts">
                  <span><strong>{stats?.analysed_frames ?? "—"}</strong> frames</span>
                  <span><strong>{stats?.episode_count ?? "—"}</strong> episodes</span>
                  <span><strong>{
                    duration(stats?.average_processing_seconds)
                  }</strong> avg. processing</span>
                </div>
                <button type="button" className="outline-button"
                  onClick={() => openDetails(item.id)}>
                  View Session Details
                </button>
              </div>
            </article>;
          })}
        </div>
        {sessions.length > 25 && <p className="muted">
          Summary statistics are preloaded for the 25 latest sessions.
          Open an older session to view its full statistics.
        </p>}
      </section>
    </> : <>
      <button type="button" className="outline-button ppe-ms-back"
        onClick={() => {
          setSelectedId("");
          setDetails(null);
          setError("");
        }}>
        ← Back to Sessions
      </button>

      {loading && <p className="muted">Loading session details...</p>}

      {session && <>
        <section className="panel ppe-ms-panel">
          <div className="ppe-ms-session-head">
            <div>
              <h3>{session.camera} · {session.location}</h3>
              <span className="ppe-ms-id">{session.id}</span>
            </div>
            <SessionBadge status={session.status} />
          </div>
          <div className="ppe-ms-meta">
            <span><b>Started</b> {time(session.started_at)}</span>
            <span><b>Ended</b> {
              session.ended_at ? time(session.ended_at) : "Ongoing"
            }</span>
            <span><b>AI model</b> {session.model}</span>
            <span><b>Interval</b> {session.sampling_interval_seconds}s</span>
            <span><b>Last successful analysis</b> {
              time(session.last_successful_analysis_at)
            }</span>
          </div>
          <div className="ppe-ms-report-actions">
            <button type="button"
              onClick={() => setReportOpen(true)}>
              Preview / Export Session PDF
            </button>
            <p className="muted">
              Includes session statistics, grouped incidents, events
              and selected saved evidence.
            </p>
          </div>
        </section>

        <h3 className="ppe-ms-section-title">Session Performance</h3>
        <div className="ppe-ms-metrics ppe-ms-metrics-detail">
          <Stat label="Frames analysed" value={statistics.analysed_frames} />
          <Stat label="Flagged frames" value={statistics.flagged_frames} />
          <Stat label="Compliant frames" value={statistics.compliant_frames} />
          <Stat label="Unverified frames" value={statistics.unverified_frames} />
          <Stat label="Failed analyses" value={statistics.failed_frames} />
          <Stat label="Violation episodes" value={statistics.episode_count} />
          <Stat label="Skipped captures" value={
            statistics.skipped_captures_in_recent_events
          } note="Recent event log" />
          <Stat label="Average processing" value={
            duration(statistics.average_processing_seconds)
          } />
          <Stat label="Median processing" value={
            duration(medianSeconds)
          } note="Typical frame time" />
        </div>

        <div className="ppe-ms-compact-grid">
          <div className="ppe-ms-compact-left">
        <section className="panel ppe-ms-panel">
          <h3>Frame Assessment Breakdown</h3>
          <div className="ppe-ms-breakdown">
            {[
              ["compliant", "Compliant", statistics.compliant_frames],
              ["violation", "Flagged", statistics.flagged_frames],
              ["unverified", "Unverified", statistics.unverified_frames],
              ["other", "No workers", statistics.no_worker_frames],
              ["failed", "Failed", statistics.failed_frames],
            ].map(([tone, label, count]) => (
              <div className="ppe-ms-bar-row" key={tone}>
                <span>{label}</span>
                <div className="ppe-ms-bar-track">
                  <div className={`ppe-ms-bar-fill ${tone}`}
                    style={{ width: `${
                      statistics.attempted_frames
                        ? 100 * (Number(count) || 0)
                          / statistics.attempted_frames
                        : 0
                    }%` }} />
                </div>
                <strong>{count ?? 0}</strong>
              </div>
            ))}
          </div>
        </section>

        <h3 className="ppe-ms-section-title">
          Grouped PPE Incidents ({incidents.length})
        </h3>
        <section className="panel ppe-ms-panel">
          {!incidents.length ? (
            <p className="ppe-ms-empty">
              No definite PPE violation episodes were recorded.
            </p>
          ) : incidents.map((incident) => (
            <article className="ppe-ms-incident" key={incident.id}>
              <div className="ppe-ms-session-head">
                <div>
                  <strong>Incident #{incident.id}</strong>
                  <small>{incident.issue || "PPE concern detected"}</small>
                </div>
                <SessionBadge status={incident.episode_state} />
              </div>
              <div className="ppe-ms-meta">
                <span><b>Episode</b> {incident.episode_id}</span>
                <span><b>First detected</b> {
                  time(incident.episode_started_at)
                }</span>
                <span><b>Last flagged</b> {
                  time(incident.episode_last_flagged_at)
                }</span>
                <span><b>Detections</b> {
                  incident.detection_count ?? 1
                }</span>
                <span><b>Human review</b> {
                  incident.status === "Review"
                    ? "Under Review" : incident.status
                }</span>
              </div>
              <div className="ppe-ms-incident-actions">
                <span className="muted">
                  Episode state and human review status are independent.
                </span>
                <button type="button" className="outline-button"
                  onClick={() => onOpenIncident?.(incident.id)}>
                  Open Incident #{incident.id}
                </button>
              </div>
            </article>
          ))}
        </section>

          </div>

          <div className="ppe-ms-compact-right">
            <div className="ppe-ms-activity-tabs"
              role="tablist" aria-label="Session activity views">
              <button type="button" role="tab"
                aria-selected={activityTab === "events"}
                className={activityTab === "events" ? "active" : ""}
                onClick={() => setActivityTab("events")}>
                Event Timeline ({events.length})
              </button>
              <button type="button" role="tab"
                aria-selected={activityTab === "frames"}
                className={activityTab === "frames" ? "active" : ""}
                onClick={() => setActivityTab("frames")}>
                Frame Observations ({frames.length})
              </button>
            </div>

            <div role="tabpanel" className={
              activityTab === "events"
                ? "ppe-ms-tab-body"
                : "ppe-ms-tab-body ppe-ms-tab-hidden"
            }>
        <h3 className="ppe-ms-section-title">
          Session Event Timeline ({events.length})
        </h3>
        <section className="panel ppe-ms-panel">
          {!events.length ? <p className="ppe-ms-empty">
            No session events have been saved.
          </p> : (
            <ol className="ppe-ms-timeline">
              {events.slice(0, eventLimit).map((event) => (
                <li key={event.id}>
                  <div className="ppe-ms-event-dot" />
                  <div className="ppe-ms-event-content">
                    <strong>{title(event.event_type)}</strong>
                    <time>{time(event.occurred_at)}</time>
                    {eventDescription(event) && (
                      <p>{eventDescription(event)}</p>
                    )}
                    {event.incident_id && (
                      <button type="button" className="text-button"
                        onClick={() => onOpenIncident?.(event.incident_id)}>
                        View incident #{event.incident_id}
                      </button>
                    )}
                  </div>
                </li>
              ))}
            </ol>
          )}
          {eventLimit < events.length && (
            <button type="button" className="outline-button"
              onClick={() => setEventLimit((value) => value + 30)}>
              Show more events
            </button>
          )}
          {events.length >= 500 && <p className="muted">
            Showing up to 500 most recent saved events.
          </p>}
        </section>

            </div>

            <div role="tabpanel" className={
              activityTab === "frames"
                ? "ppe-ms-tab-body"
                : "ppe-ms-tab-body ppe-ms-tab-hidden"
            }>
        <h3 className="ppe-ms-section-title">
          Chronological Frame Observations
        </h3>
        <section className="panel ppe-ms-panel">
          <div className="ppe-ms-toolbar">
            <select aria-label="Filter frame assessments"
              value={frameFilter}
              onChange={(e) => setFrameFilter(e.target.value)}>
              <option value="all">All frames</option>
              <option value="violation">Flagged</option>
              <option value="unverified">Unverified / Other</option>
              <option value="compliant">Compliant</option>
            </select>
            <select aria-label="Sort frame observations"
              value={frameOrder}
              onChange={(e) => setFrameOrder(e.target.value)}>
              <option value="newest">Newest first</option>
              <option value="oldest">Oldest first</option>
            </select>
          </div>

          <p className="muted">
            {filteredFrames.length} matching frames ·
            Latest 500 saved observations available per session.
          </p>

          <div className="ppe-ms-frame-layout">
            <div className="ppe-ms-frame-list">
              {filteredFrames.map((frame) => (
                <button type="button" key={frame.id}
                  className={`ppe-ms-frame-item ${
                    pickedFrame?.id === frame.id ? "selected" : ""
                  }`}
                  onClick={() => setSelectedFrameId(frame.id)}>
                  <span>
                    <strong>Frame #{frame.frame_sequence || frame.id}</strong>
                    <small>{time(frame.captured_at || frame.analyzed_at)}</small>
                  </span>
                  <span className={`ppe-ms-frame-status ${
                    frame.overall_status
                  }`}>{title(frame.overall_status)}</span>
                </button>
              ))}
              {!filteredFrames.length && (
                <p className="ppe-ms-empty">
                  No saved frames match this filter.
                </p>
              )}
            </div>

            <div className="ppe-ms-frame-detail">
              {pickedFrame ? <>
                <div className="ppe-ms-session-head">
                  <div>
                    <h4>Frame #{pickedFrame.frame_sequence || pickedFrame.id}</h4>
                    <small>{time(
                      pickedFrame.captured_at || pickedFrame.analyzed_at
                    )}</small>
                  </div>
                  <span className={`ppe-ms-frame-status ${
                    pickedFrame.overall_status
                  }`}>{title(pickedFrame.overall_status)}</span>
                </div>

                <SavedFrameImage url={pickedFrame.evidence_url} />

                <div className="ppe-ms-frame-ppe">
                  {["helmet", "vest", "boots"].map((item) => (
                    <div key={item}>
                      <span>{title(item)}</span>
                      <strong className={
                        pickedFrame[`${item}_violation`] || "unclear"
                      }>{ppeLabel(pickedFrame[`${item}_violation`])}</strong>
                    </div>
                  ))}
                </div>

                <div className="ppe-ms-meta">
                  <span><b>Workers</b> {
                    pickedFrame.worker_count ?? "—"
                  }</span>
                  <span><b>Processing</b> {
                    duration(pickedFrame.processing_seconds)
                  }</span>
                  <span><b>Capture</b> {
                    title(pickedFrame.capture_mode || "automatic")
                  }</span>
                  {pickedFrame.incident_id && (
                    <span><b>Incident</b> #{pickedFrame.incident_id}</span>
                  )}
                </div>

                {pickedFrame.error_text && (
                  <p className="ppe-ms-error">
                    {pickedFrame.error_text}
                  </p>
                )}
                {pickedFrame.incident_id && (
                  <button type="button" className="outline-button"
                    onClick={() => onOpenIncident?.(
                      pickedFrame.incident_id
                    )}>
                    Open Linked Incident
                  </button>
                )}
              </> : <p className="ppe-ms-empty">
                Select a saved frame to inspect its PPE assessment.
              </p>}
            </div>
          </div>
        </section>
            </div>
          </div>
        </div>
      </>}
    </>}

    {reportOpen && session && (
      <SessionReportPreview
        session={session}
        statistics={statistics}
        incidents={incidents}
        events={events}
        onClose={() => setReportOpen(false)}
      />
    )}

    <p className="muted ppe-ms-disclaimer">
      These records contain AI assessments, not confirmed safety findings.
      Unclear results and interruptions do not verify PPE compliance.
    </p>
  </section>;
}
