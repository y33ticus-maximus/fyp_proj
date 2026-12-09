import { useCallback, useEffect, useState } from "react";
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

export default function TelegramDeliveries({ onOpenIncident }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [filter, setFilter] = useState("all");
  const [updated, setUpdated] = useState(null);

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
                <th>Method</th>
                <th>Last attempt</th>
                <th>Sent</th>
                <th>Details</th>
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

                  <td>
                    {item.delivery_method === "sendPhoto"
                      ? "Photo + text"
                      : item.delivery_method === "sendMessage"
                        ? "Text only"
                        : "?"}
                  </td>

                  <td>{displayTime(item.last_attempt_at)}</td>
                  <td>{displayTime(item.sent_at)}</td>

                  <td className="tg-detail">
                    {item.last_error
                      || (item.next_retry_at
                        ? `Retry: ${displayTime(item.next_retry_at)}`
                        : item.telegram_message_id != null
                          ? `Message #${item.telegram_message_id}`
                          : "?")}
                  </td>
                </tr>
              ))}

              {visible.length === 0 && (
                <tr>
                  <td colSpan="7" className="tg-empty">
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
    </div>
  );
}
