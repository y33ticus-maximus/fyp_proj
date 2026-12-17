import { PolicySummary, policyOf } from "./PPEConfiguration";
import { useEffect, useState } from "react";
import "./SessionReportPreview.css";

const MAX_FRAMES = 6;

function displayTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";

  return new Intl.DateTimeFormat("en-SG", {
    timeZone: "Asia/Singapore",
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
}

function nice(value) {
  return String(value || "Unknown")
    .replaceAll("_", " ")
    .replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function EvidenceThumb({ frame }) {
  const [failed, setFailed] = useState(false);

  useEffect(() => setFailed(false), [frame?.evidence_url]);

  if (!frame?.evidence_url || failed) {
    return <div className="ppe-srp-no-image">Image unavailable</div>;
  }

  return <img
    src={frame.evidence_url}
    alt={`Saved frame ${frame.frame_sequence || frame.id}`}
    onError={() => setFailed(true)}
    loading="lazy"
  />;
}

export default function SessionReportPreview({
  session,
  statistics = {},
  incidents = [],
  events = [],
  onClose,
}) {
  const simulated = String(session.model || "").startsWith("SIMULATION:");
  const [frames, setFrames] = useState([]);
  const [selectedIds, setSelectedIds] = useState([]);
  const [recommendedIds, setRecommendedIds] = useState([]);
  const [totalEvidence, setTotalEvidence] = useState(0);
  const [loading, setLoading] = useState(true);
  const [exporting, setExporting] = useState(false);
  const [error, setError] = useState("");
  const [selectionMode, setSelectionMode] = useState("automatic");

  useEffect(() => {
    let cancelled = false;

    async function loadOptions() {
      setLoading(true);
      setError("");

      try {
        const response = await fetch(
          `/api/live/sessions/${encodeURIComponent(session.id)}/report-options`
        );
        const result = await response.json().catch(() => ({}));
        if (!response.ok) {
          throw new Error(result.detail ||
            `Could not load saved evidence (${response.status})`);
        }

        if (!cancelled) {
          setFrames(result.availableFrames || []);
          setRecommendedIds(result.recommendedIds || []);
          setSelectedIds(result.recommendedIds || []);
          setTotalEvidence(result.totalEvidence || 0);
        }
      } catch (err) {
        if (!cancelled) setError(err.message);
      } finally {
        if (!cancelled) setLoading(false);
      }
    }

    void loadOptions();

    return () => { cancelled = true; };
  }, [session.id]);

  useEffect(() => {
    function onKeyDown(event) {
      if (event.key === "Escape" && !exporting) onClose();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [exporting, onClose]);

  const selectedFrames = frames
    .filter((frame) => selectedIds.includes(frame.id))
    .slice()
    .sort((a, b) =>
      (Date.parse(a.captured_at || a.analyzed_at || "") || 0) -
      (Date.parse(b.captured_at || b.analyzed_at || "") || 0));

  function toggleFrame(id) {
    setSelectionMode("manual");
    setError("");
    setSelectedIds((current) =>
      current.includes(id)
        ? current.filter((value) => value !== id)
        : current.length < MAX_FRAMES
          ? [...current, id]
          : current
    );
  }

  function resetSelection() {
    setSelectedIds(recommendedIds);
    setSelectionMode("automatic");
    setError("");
  }

  async function downloadPdf() {
    setError("");
    setExporting(true);

    try {
      const response = await fetch(
        `/api/live/sessions/${encodeURIComponent(session.id)}/summary-report`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ analysis_ids: selectedIds }),
        }
      );

      if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        throw new Error(body.detail ||
          `PDF generation failed (${response.status})`);
      }

      const blob = await response.blob();
      if (!blob.size) throw new Error("The generated PDF was empty.");

      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `PPE_Session_${session.id}_Summary.pdf`;

      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();

      setTimeout(() => URL.revokeObjectURL(url), 60000);
    } catch (err) {
      setError(err.message);
    } finally {
      setExporting(false);
    }
  }

  return <div className="ppe-srp-backdrop"
    onMouseDown={(event) => {
      if (event.target === event.currentTarget && !exporting) onClose();
    }}>
    <section className="ppe-srp-dialog"
      role="dialog"
      aria-modal="true"
      aria-labelledby="ppe-srp-title">

      <header className="ppe-srp-header">
        <div>
          <span>SESSION DOCUMENTATION</span>
          <h2 id="ppe-srp-title">Session Summary Report</h2>
          <p>Review report contents and select saved evidence.</p>
        </div>
        <button type="button" className="outline-button"
          disabled={exporting} onClick={onClose}>
          Close
        </button>
      </header>

      <div className="ppe-srp-body">
        <div className="ppe-srp-paper">
          <div className="ppe-srp-paper-head">
            <span>PPE SAFETY MONITORING</span>
            <h3>{simulated ? "Simulated Monitoring Session Summary" : "Monitoring Session Summary"}</h3>
            <p>{simulated ? "SIMULATION ONLY — predefined results, not actual AI predictions." : "AI assessments require human verification."}</p>
          </div>

          <h4>Session Overview</h4>
          <div className="ppe-srp-metadata">
            {[
              ["Session", session.id],
              ["Camera", session.camera],
              ["Location", session.location],
              [simulated ? "Analysis source" : "Model", session.model],
              ["Status", nice(session.status)],
              ["Sampling", `${session.sampling_interval_seconds}s`],
              ["Start", displayTime(session.started_at)],
              ["End", session.ended_at
                ? displayTime(session.ended_at) : "Ongoing"],
            ].map(([label, value]) => (
              <div key={label}>
                <span>{label}</span>
                <strong>{value}</strong>
              </div>
            ))}
          </div>

          <h4>{simulated ? "Simulated workflow results" : "Performance Summary"}</h4>
          <PolicySummary config={policyOf(session)} heading="Session PPE requirements" />
          <div className="ppe-srp-stat-grid">
            {[
              ["Frames analysed", statistics.analysed_frames],
              ["Flagged frames", statistics.flagged_frames],
              ["Compliant frames", statistics.compliant_frames],
              ["Unverified", statistics.unverified_frames],
              ["Episodes", statistics.episode_count],
              [simulated ? "Average simulation processing" : "Average processing",
                statistics.average_processing_seconds == null
                  ? "—"
                  : `${Number(statistics.average_processing_seconds).toFixed(2)}s`],
            ].map(([label, value]) => (
              <div key={label}>
                <strong>{value ?? "—"}</strong>
                <span>{label}</span>
              </div>
            ))}
          </div>

          <h4>Grouped PPE Incidents</h4>
          {incidents.length ? (
            <div className="ppe-srp-incident-list">
              {incidents.slice(0, 8).map((incident) => (
                <div key={incident.id}>
                  <strong>Incident #{incident.id}</strong>
                  <span>{incident.issue || "PPE concern"} · {
                    nice(incident.episode_state)
                  } · Review: {incident.status}</span>
                </div>
              ))}
              {incidents.length > 8 && (
                <p>+ {incidents.length - 8} more incidents in the full PDF.</p>
              )}
            </div>
          ) : <p>No grouped violation episodes recorded.</p>}

          <h4>Session Event Timeline</h4>
          <p>{events.length} recent event records in the session viewer.
            Significant events will be included in the PDF.</p>

          <h4>Selected Evidence</h4>
          {selectedFrames.length ? (
            <div className="ppe-srp-selected-grid">
              {selectedFrames.map((frame) => (
                <article key={frame.id}>
                  <EvidenceThumb frame={frame} />
                  <strong>Frame #{frame.frame_sequence || frame.id}</strong>
                  <span>{displayTime(
                    frame.captured_at || frame.analyzed_at
                  )} · {nice(frame.overall_status)}</span>
                  <button type="button" onClick={() => toggleFrame(frame.id)}>
                    Remove
                  </button>
                </article>
              ))}
            </div>
          ) : <p>No evidence selected. The PDF will contain session records
            without embedded photographs.</p>}

          <div className="ppe-srp-disclaimer">
            This preview summarises the report contents. The downloaded
            document is formatted as a printable A4 PDF and uses saved
            database records at the moment of export.
          </div>
        </div>

        <aside className="ppe-srp-controls">
          <div className="ppe-srp-controls-head">
            <div>
              <h3>Evidence Selection</h3>
              <p>Choose up to six saved webcam frames.</p>
            </div>
            <span>{selectedIds.length} / {MAX_FRAMES}</span>
          </div>

          <div className="ppe-srp-selection-tools">
            <span>{selectionMode === "automatic"
              ? "Automatically recommended frames"
              : "Manual selection"}</span>
            <button type="button" className="outline-button"
              disabled={loading} onClick={resetSelection}>
              Reset to Automatic
            </button>
          </div>

          {loading && <p>Checking saved evidence...</p>}

          {!loading && totalEvidence > frames.length && (
            <p className="ppe-srp-info">
              Showing the latest {frames.length} of {totalEvidence}
              saved photographs.
            </p>
          )}

          <div className="ppe-srp-frame-options">
            {frames.map((frame) => {
              const checked = selectedIds.includes(frame.id);
              const disabled = !checked &&
                selectedIds.length >= MAX_FRAMES;

              return <label key={frame.id}
                className={`ppe-srp-option ${checked ? "selected" : ""}`}>
                <input type="checkbox"
                  checked={checked}
                  disabled={disabled}
                  onChange={() => toggleFrame(frame.id)}
                />
                <div className="ppe-srp-option-image">
                  <EvidenceThumb frame={frame} />
                </div>
                <div>
                  <strong>Frame #{frame.frame_sequence || frame.id}</strong>
                  <small>{nice(frame.overall_status)}</small>
                  <small>{displayTime(
                    frame.captured_at || frame.analyzed_at
                  )}</small>
                  {recommendedIds.includes(frame.id) && (
                    <em>Recommended</em>
                  )}
                </div>
              </label>;
            })}

            {!loading && !frames.length && (
              <p>No saved images were found for this session.
                You can still export the text-only session report.</p>
            )}
          </div>
        </aside>
      </div>

      <footer className="ppe-srp-footer">
        <div>
          {error && <p className="ppe-srp-error" role="alert">{error}</p>}
          <small>
            {selectedIds.length} image(s) selected.
            Existing incident reports remain separate.
          </small>
        </div>
        <button type="button"
          disabled={loading || exporting}
          onClick={downloadPdf}>
          {exporting ? "Generating PDF..." : "Download Session PDF"}
        </button>
      </footer>
    </section>
  </div>;
}
