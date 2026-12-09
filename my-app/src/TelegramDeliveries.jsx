import { useCallback, useEffect, useRef, useState } from "react";
import "./TelegramDeliveries.css";

const statuses = [
  "sent", "pending", "sending",
  "failed", "uncertain", "skipped"
];

function displayTime(value) {
  if (!value) return "?";

  const text = String(value);
  const date = new Date(
    text.includes("T")
      ? text
      : text.replace(" ", "T") + "Z"
  );

  if (Number.isNaN(date.getTime())) return "?";

  return new Intl.DateTimeFormat("en-SG", {
    timeZone: "Asia/Singapore",
    day: "2-digit",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false
  }).format(date);
}

export default function TelegramDeliveries({ onOpenIncident, incidents = [] }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [filter, setFilter] = useState("all");
  const [updated, setUpdated] = useState(null);

  const [selectedDeliveryId, setSelectedDeliveryId] = useState(null);
  const [fallbackMedia, setFallbackMedia] = useState({});
  const checkedMedia = useRef(new Set());

  useEffect(() => {
    if (selectedDeliveryId == null) return;

    const close = (event) => {
      if (event.key === "Escape") setSelectedDeliveryId(null);
    };

    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [selectedDeliveryId]);

  // Retrieve evidence for older incidents whose summary has no image URL.
  useEffect(() => {
    if (selectedDeliveryId == null) return;

    const incident = incidents.find(
      (item) => Number(item.id) === Number(selectedDeliveryId)
    );

    if (
      incident?.evidenceUrl ||
      fallbackMedia[selectedDeliveryId] ||
      checkedMedia.current.has(selectedDeliveryId)
    ) return;

    checkedMedia.current.add(selectedDeliveryId);
    const controller = new AbortController();

    fetch(`/api/incidents/${selectedDeliveryId}/analyses`, {
      signal: controller.signal
    })
      .then((response) => {
        if (!response.ok) throw new Error("Evidence unavailable");
        return response.json();
      })
      .then((result) => {
        const frames = Array.isArray(result.analyses)
          ? result.analyses : [];

        const image = frames.find(
          (frame) => frame.evidence_url &&
            (frame.overall_status === "violation" ||
             [frame.helmet_violation, frame.vest_violation,
              frame.boots_violation].includes("yes"))
        ) || frames.find((frame) => frame.evidence_url);

        if (image && !controller.signal.aborted) {
          setFallbackMedia((previous) => ({
            ...previous,
            [selectedDeliveryId]: image.evidence_url
          }));
        }
      })
      .catch((error) => {
        if (error.name !== "AbortError") {
          console.warn("Telegram evidence:", error.message);
        }
      });

    return () => controller.abort();
  }, [selectedDeliveryId, incidents, fallbackMedia]);


  const refresh = useCallback(async (signal) => {
    setLoading(true);

    try {
      const response = await fetch(
        "/api/telegram/deliveries?limit=200",
        { cache: "no-store", signal }
      );

      if (!response.ok) {
        throw new Error(
          response.status === 403
            ? "Delivery diagnostics are restricted to local access."
            : `Delivery request failed (HTTP ${response.status}).`
        );
      }

      const result = await response.json();

      if (!Array.isArray(result.deliveries)) {
        throw new Error("Unexpected API response.");
      }

      if (signal?.aborted) return;

      setData(result);
      setUpdated(new Date());
      setError("");
    } catch (err) {
      if (!signal?.aborted && err.name !== "AbortError") {
        setError(err.message);
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();

    void refresh(controller.signal);

    const timer = window.setInterval(() => {
      if (!document.hidden) {
        void refresh(controller.signal);
      }
    }, 15000);

    return () => {
      window.clearInterval(timer);
      controller.abort();
    };
  }, [refresh]);

  const counts = data?.counts || {};
  const records = data?.deliveries || [];

  const selectedDelivery = selectedDeliveryId == null
    ? null
    : records.find(
        (item) => Number(item.incident_id) === Number(selectedDeliveryId)
      );

  const selectedIncident = selectedDelivery
    ? incidents.find(
        (item) => Number(item.id) === Number(selectedDelivery.incident_id)
      )
    : null;

  const selectedEvidence = selectedIncident?.evidenceUrl
    || fallbackMedia[selectedDeliveryId]
    || null;

  const visible = records.filter(
    (item) => filter === "all" || item.status === filter
  );

  return (
    <div className="tg-page">
      <div className="tg-heading">
        <div>
          <p className="eyebrow">NOTIFICATION MONITORING</p>
          <h2>Telegram Delivery Status</h2>
          <p className="muted">
            Delivery confirmations, retry attempts and recent alerts.
          </p>
        </div>

        <button
          type="button"
          disabled={loading}
          onClick={() => void refresh()}
        >
          {loading ? "Refreshing..." : "Refresh"}
        </button>
      </div>

      {error && (
        <div className="tg-error" role="alert">{error}</div>
      )}

      <div className="tg-connection">
        <span className={
          data?.active ? "tg-dot active" : "tg-dot"
        } />
        <strong>
          {data?.active ? "Notifier active" : "Notifier unavailable"}
        </strong>
        <span className="muted">
          {updated
            ? `Last updated: ${updated.toLocaleTimeString("en-SG")}`
            : "Waiting for data"}
          {" ? "}Refreshes every 15 seconds
        </span>
      </div>

      <div className="tg-summary">
        {statuses.map((status) => (
          <article className="tg-card" key={status}>
            <span>{status === "uncertain"
              ? "Needs checking"
              : status.charAt(0).toUpperCase() + status.slice(1)}
            </span>
            <strong>{counts[status] ?? "?"}</strong>
            <i className={`tg-indicator ${status}`} />
          </article>
        ))}
      </div>

      <section className="panel tg-panel">
        <div className="tg-table-heading">
          <div>
            <h3>Recent Telegram alerts</h3>
            <p className="muted">
              Showing {visible.length} of {records.length} recent records
            </p>
          </div>

          <label>
            Filter status
            <select
              value={filter}
              onChange={(event) => setFilter(event.target.value)}
            >
              <option value="all">All</option>
              {statuses.map((status) => (
                <option key={status} value={status}>
                  {status}
                </option>
              ))}
            </select>
          </label>
        </div>

        <div className="tg-table-scroll">
          <table className="tg-table">
            <thead>
              <tr>
                <th>Incident</th>
                <th>Status</th>
                <th>Attempts</th>
                <th>Last attempt</th>
                <th>Sent</th>
                <th>Media</th>
                <th>Delivery info</th>
                <th>Action</th>
              </tr>
            </thead>

            <tbody>
              {visible.map((item) => (
                <tr key={item.incident_id}>
                  <td>
                    <button
                      className="tg-incident-link"
                      onClick={() =>
                        onOpenIncident?.(item.incident_id)
                      }
                    >
                      #{item.incident_id}
                    </button>
                  </td>

                  <td>
                    <span className={`tg-status ${item.status}`}>
                      {item.status}
                    </span>
                  </td>

                  <td>{item.attempts ?? 0}</td>


                  <td>{displayTime(item.last_attempt_at)}</td>
                  <td>{displayTime(item.sent_at)}</td>

                  <td className="tg-media-cell">
                    {(() => {
                      const incident = incidents.find(
                        (record) =>
                          Number(record.id) === Number(item.incident_id)
                      );

                      const image = incident?.evidenceUrl
                        || fallbackMedia[item.incident_id];

                      return image ? (
                        <button
                          type="button"
                          className="tg-media-preview"
                          title="View saved PPE evidence"
                          onClick={() =>
                            setSelectedDeliveryId(item.incident_id)
                          }
                        >
                          <img
                            src={image}
                            alt={`Evidence for incident ${item.incident_id}`}
                            loading="lazy"
                          />
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="tg-media-missing"
                          onClick={() =>
                            setSelectedDeliveryId(item.incident_id)
                          }
                        >
                          View
                        </button>
                      );
                    })()}
                  </td>

                  <td className="tg-detail">
                    {item.last_error
                      || (item.next_retry_at
                        ? `Retry: ${displayTime(item.next_retry_at)}`
                        : item.telegram_message_id != null
                          ? `Message #${item.telegram_message_id}`
                          : "?")}
                  </td>

                  <td className="tg-action-cell">
                    <button
                      type="button"
                      className="tg-details-button"
                      onClick={() => setSelectedDeliveryId(item.incident_id)}
                    >
                      Details
                    </button>
                  </td>
                </tr>
              ))}

              {visible.length === 0 && (
                <tr>
                  <td colSpan="8" className="tg-empty">
                    {data
                      ? "No deliveries match this filter."
                      : "Loading delivery records..."}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>

        <p className="tg-note">
          Sent means Telegram accepted the message, not that it
          was read. Uncertain deliveries require manual checking
          to avoid duplicate alerts.
        </p>
      </section>

      {selectedDelivery && (
        <div
          className="tg-detail-backdrop"
          onMouseDown={(event) => {
            if (event.target === event.currentTarget) {
              setSelectedDeliveryId(null);
            }
          }}
        >
          <section
            className="tg-detail-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="tg-detail-title"
          >
            <header className="tg-detail-header">
              <div>
                <p className="eyebrow">TELEGRAM ALERT</p>
                <h2 id="tg-detail-title">
                  Incident #{selectedDelivery.incident_id}
                </h2>
                <span className={`tg-status ${selectedDelivery.status}`}>
                  {selectedDelivery.status}
                </span>
              </div>

              <button
                type="button"
                className="outline-button"
                onClick={() => setSelectedDeliveryId(null)}
                aria-label="Close Telegram alert details"
              >
                ? Close
              </button>
            </header>

            <div className="tg-detail-grid">
              <section className="tg-detail-evidence">
                <h3>Saved PPE evidence</h3>

                {selectedEvidence ? (
                  <img
                    src={selectedEvidence}
                    alt={`Saved evidence for incident ${selectedDelivery.incident_id}`}
                  />
                ) : (
                  <div className="tg-detail-no-evidence">
                    No saved evidence preview available.
                  </div>
                )}

                <p>
                  This is the incident's saved evidence preview.
                  It may not be the exact frame originally attached
                  to Telegram if the incident was later updated.
                </p>
              </section>

              <section className="tg-detail-info">
                <h3>Incident information</h3>
                <dl>
                  {[
                    ["Concern", selectedIncident?.issue || "?"],
                    ["Location", selectedIncident?.location || "?"],
                    ["Camera / source", selectedIncident?.camera || "?"],
                    ["AI model", selectedIncident?.model || "?"],
                    ["Incident status", selectedIncident?.status || "?"],
                  ].map(([label, value]) => (
                    <div key={label}>
                      <dt>{label}</dt>
                      <dd>{value}</dd>
                    </div>
                  ))}
                </dl>
              </section>
            </div>

            <section className="tg-delivery-information">
              <h3>Delivery information</h3>

              <dl>
                {[
                  ["Status", selectedDelivery.status],
                  ["Attempts", selectedDelivery.attempts ?? 0],
                  ["Last attempt", displayTime(selectedDelivery.last_attempt_at)],
                  ["Time sent", displayTime(selectedDelivery.sent_at)],
                  ["Next retry", displayTime(selectedDelivery.next_retry_at)],
                  ["Telegram message ID",
                    selectedDelivery.telegram_message_id ?? "?"],
                  ["Notification type",
                    selectedDelivery.delivery_method === "sendPhoto"
                      ? "Photo + text"
                      : selectedDelivery.delivery_method === "sendMessage"
                        ? "Text only" : "?"],
                ].map(([label, value]) => (
                  <div key={label}>
                    <dt>{label}</dt>
                    <dd>{value}</dd>
                  </div>
                ))}
              </dl>

              {selectedDelivery.last_error && (
                <div className="tg-delivery-error">
                  <strong>Last delivery error</strong>
                  <p>{selectedDelivery.last_error}</p>
                </div>
              )}
            </section>

            <footer className="tg-detail-footer">
              <button
                type="button"
                onClick={() => {
                  setSelectedDeliveryId(null);
                  onOpenIncident?.(selectedDelivery.incident_id);
                }}
              >
                Open full incident details
              </button>
            </footer>
          </section>
        </div>
      )}
    </div>
  );
}
