
import { PolicySummary, footwearLabel, policyOf } from "./PPEConfiguration";
import { useEffect, useRef, useState } from "react";
import "./LiveCamera.css";
import { LocationField } from "./MonitoringLocations";

const SESSION_KEY = "ppe-live-session-v1";

async function api(path, options) {
  const response = await fetch(path, options);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(
      typeof body.detail === "string"
        ? body.detail
        : `Request failed (${response.status})`
    );
  }
  return body;
}

const jsonPost = (body) => ({
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

function displayTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return new Intl.DateTimeFormat("en-SG", {
    timeZone: "Asia/Singapore",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

function displaySeconds(value) {
  return Number.isFinite(Number(value)) && value != null
    ? `${Number(value).toFixed(2)}s`
    : "—";
}

export default function LiveCamera({ onResult, onOpenIncidents, onOpenSession, active = true }) {
  const videoRef = useRef(null);
  const streamRef = useRef(null);
  const sessionRef = useRef(null);
  const busyRef = useRef(false);
  const stopPendingRef = useRef(false);
  const nextCaptureRef = useRef(0);
  const intervalRef = useRef(30);
  const captureFunctionRef = useRef(null);

  const [cameraReady, setCameraReady] = useState(false);
  const [devices, setDevices] = useState([]);
  const [deviceId, setDeviceId] = useState("");
  const [cameraName, setCameraName] = useState("CAM-01");
  const [location, setLocation] = useState("Test Site");
  const [models, setModels] = useState(["qwen3.8:27b"]);
  const [simulationModels, setSimulationModels] = useState([]);
  const [model, setModel] = useState("qwen3.8:27b");
  const [intervalInput, setIntervalInput] = useState("30");
  const [session, setSession] = useState(null);
  const [details, setDetails] = useState(null);
  const [latest, setLatest] = useState(null);
  const [busy, setBusy] = useState(false);
  const [working, setWorking] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [now, setNow] = useState(Date.now());

  const monitoring = !!session && session.status !== "stopped";
  const stats = details?.statistics || {};
  const activeEpisode = details?.incidents?.find(
    (item) => ["active", "interrupted"].includes(item.episode_state)
  );
  const latestFrame = details?.frames?.[0];
  const currentResult = latest || latestFrame;

  async function refreshSession(id) {
    const data = await api(
      `/api/live/sessions/${encodeURIComponent(id)}?frame_limit=40`
    );
    sessionRef.current = data.session;
    setSession(data.session);
    setDetails(data);
    return data;
  }

  function closeCamera() {
    streamRef.current?.getTracks().forEach((track) => track.stop());
    streamRef.current = null;
    if (videoRef.current) videoRef.current.srcObject = null;
    setCameraReady(false);
  }

  async function markInterrupted(reason) {
    const id = sessionRef.current?.id;
    if (!id || sessionRef.current.status === "stopped") return;
    try {
      const data = await api(
        `/api/live/sessions/${encodeURIComponent(id)}/interrupt`,
        jsonPost({ reason })
      );
      if (sessionRef.current?.id === id) {
        sessionRef.current = data;
        setSession(data);
      }
    } catch (err) {
      setError(err.message);
    }
  }

  async function refreshCameraDevices() {
    if (!navigator.mediaDevices?.enumerateDevices) {
      throw new Error("Camera enumeration is unavailable.");
    }

    const list = await navigator.mediaDevices.enumerateDevices();
    setDevices(
      list.filter((item) => item.kind === "videoinput")
    );
  }

  async function openCamera(requestedDeviceId = deviceId) {
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error(
        "Camera access requires localhost or HTTPS."
      );
    }

    // Acquire the new source before releasing the old one.
    const previousStream = streamRef.current;

    const stream = await navigator.mediaDevices.getUserMedia({
      audio: false,
      video: requestedDeviceId
        ? { deviceId: { exact: requestedDeviceId } }
        : { width: { ideal: 1280 }, height: { ideal: 720 } },
    });

    const video = videoRef.current;

    if (!video) {
      stream.getTracks().forEach((track) => track.stop());
      throw new Error("Camera preview is unavailable.");
    }

    try {
      video.srcObject = stream;
      await video.play();
    } catch (err) {
      stream.getTracks().forEach((track) => track.stop());
      video.srcObject = previousStream || null;

      if (previousStream) {
        await video.play().catch(() => {});
      }

      throw err;
    }

    // Switch succeeded: release the old camera.
    streamRef.current = stream;
    previousStream?.getTracks().forEach((track) => track.stop());

    const track = stream.getVideoTracks()[0];
    const selected =
      track.getSettings().deviceId || requestedDeviceId || "";

    setDeviceId(selected);

    track.addEventListener("ended", () => {
      if (streamRef.current !== stream) return;

      streamRef.current = null;
      setCameraReady(false);
      setError("Camera disconnected. Monitoring cannot capture frames.");
      void markInterrupted("camera_disconnected");
    });

    setCameraReady(true);
    setError("");

    try {
      await refreshCameraDevices();
    } catch (err) {
      console.warn("Could not refresh camera list:", err);
    }
  }

  function logSkippedCapture(reason) {
    const id = sessionRef.current?.id;
    if (!id || sessionRef.current.status === "stopped") return;
    void api(
      `/api/live/sessions/${encodeURIComponent(id)}/events`,
      jsonPost({
        event_type: "capture_skipped",
        details: { reason },
      })
    ).catch((err) => console.warn("Skipped-capture log:", err));
  }

  async function stopNow() {
    const id = sessionRef.current?.id;
    try {
      if (id && sessionRef.current.status !== "stopped") {
        const data = await api(
          `/api/live/sessions/${encodeURIComponent(id)}/stop`,
          { method: "POST" }
        );
        sessionRef.current = data;
        setSession(data);
        await refreshSession(id);
      }

      sessionStorage.removeItem(SESSION_KEY);
      nextCaptureRef.current = 0;
      closeCamera();
      setNotice("Monitoring stopped. Session records were preserved.");
    } catch (err) {
      setError(err.message);
    } finally {
      stopPendingRef.current = false;
      setStopping(false);
    }
  }

  async function capture(mode = "manual", selectedSessionId = null) {
    const id = selectedSessionId || sessionRef.current?.id;

    if (
      !id ||
      busyRef.current ||
      stopPendingRef.current ||
      !streamRef.current
    ) return;

    busyRef.current = true;
    setBusy(true);
    setError("");

    try {
      const video = videoRef.current;

      if (!video || video.readyState < 2 || !video.videoWidth) {
        throw new Error("Webcam frame is not ready.");
      }

      const canvas = document.createElement("canvas");
      const scale = Math.min(1, 1280 / video.videoWidth);
      canvas.width = Math.round(video.videoWidth * scale);
      canvas.height = Math.round(video.videoHeight * scale);

      canvas.getContext("2d").drawImage(
        video, 0, 0, canvas.width, canvas.height
      );

      const blob = await new Promise((resolve) =>
        canvas.toBlob(resolve, "image/jpeg", 0.85)
      );

      if (!blob) throw new Error("Could not capture webcam image.");

      const form = new FormData();
      form.append("file", blob, "live-frame.jpg");
      form.append("capture_mode", mode);
      form.append("captured_at", new Date().toISOString());

      const result = await api(
        `/api/live/sessions/${encodeURIComponent(id)}/frames`,
        { method: "POST", body: form }
      );

      setLatest(result);
      setNotice(
        result.incident_action === "created"
          ? `Incident #${result.incident_id} created.`
          : result.incident_action === "grouped"
            ? `Detection added to Incident #${result.incident_id}.`
            : result.incident_action === "episode_ended"
              ? "Two compliant assessments ended the episode."
              : "Frame analysed and saved."
      );

      await refreshSession(id);
      try {
        await onResult?.();
      } catch (err) {
        console.warn("Dashboard refresh failed:", err);
      }
    } catch (err) {
      setError(err.message);
      if (err.message.includes("Qwen is busy")) {
        logSkippedCapture("server_busy");
      }
    } finally {
      busyRef.current = false;
      setBusy(false);

      if (stopPendingRef.current) {
        void stopNow();
      }
    }
  }

  // The scheduler uses the latest capture function without
  // recreating its timer on every React render.
  captureFunctionRef.current = capture;

  async function startMonitoring() {
    if (working || busyRef.current) return;
    setWorking(true);
    setError("");
    setNotice("");

    try {
      if (!streamRef.current) await openCamera();

      let id = sessionRef.current?.id;

      if (!id || sessionRef.current.status === "stopped") {
        const interval = Number(intervalInput);
        if (!Number.isInteger(interval) || interval < 1 || interval > 300) {
          throw new Error("Sampling interval must be 1–300 seconds.");
        }

        const created = await api(
          "/api/live/sessions",
          jsonPost({
            camera: cameraName.trim(),
            location: location.trim(),
            model,
            sampling_interval_seconds: interval,
          })
        );

        sessionRef.current = created.session;
        setSession(created.session);
        setDetails(created);
        id = created.session.id;
        intervalRef.current = interval;
        sessionStorage.setItem(SESSION_KEY, id);
      } else {
        intervalRef.current =
          sessionRef.current.sampling_interval_seconds;
        setIntervalInput(String(intervalRef.current));
      }

      nextCaptureRef.current =
        Date.now() + intervalRef.current * 1000;

      setNotice("Monitoring started. Analysing the first frame.");
      await capture("automatic", id);
    } catch (err) {
      setError(err.message);
    } finally {
      setWorking(false);
    }
  }

  function stopMonitoring() {
    if (busyRef.current) {
      stopPendingRef.current = true;
      setStopping(true);
      setNotice("Stopping after the current analysis finishes.");
      return;
    }
    void stopNow();
  }

  async function applyInterval() {
    const interval = Number(intervalInput);
    if (!Number.isInteger(interval) || interval < 1 || interval > 300) {
      setError("Enter a whole number between 1 and 300.");
      return;
    }

    try {
      const id = sessionRef.current?.id;
      if (id && sessionRef.current.status !== "stopped") {
        const updated = await api(
          `/api/live/sessions/${encodeURIComponent(id)}/settings`,
          {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              sampling_interval_seconds: interval,
            }),
          }
        );
        sessionRef.current = updated;
        setSession(updated);
      }

      intervalRef.current = interval;
      nextCaptureRef.current = Date.now() + interval * 1000;
      setNotice(`Sampling interval set to ${interval} seconds.`);
      setError("");
    } catch (err) {
      setError(err.message);
    }
  }

  // Keep camera options updated when devices are connected.
  useEffect(() => {
    const media = navigator.mediaDevices;
    if (!media?.enumerateDevices) return;

    const update = () => {
      void media.enumerateDevices()
        .then((list) => {
          setDevices(
            list.filter((item) => item.kind === "videoinput")
          );
        })
        .catch((err) => {
          console.warn("Camera enumeration failed:", err);
        });
    };

    update();
    media.addEventListener?.("devicechange", update);

    return () => {
      media.removeEventListener?.("devicechange", update);
    };
  }, []);

  useEffect(() => {
    let cancelled = false;

    api("/api/models")
      .then((data) => {
        if (cancelled || !data.models?.length) return;
        setModels(data.models);
        setSimulationModels(data.simulation_models || []);
        setModel((current) =>
          [...data.models, ...(data.simulation_models || [])].includes(current) ? current : data.models[0]
        );
      })
      .catch(() => {});

    const savedId = sessionStorage.getItem(SESSION_KEY);

    if (savedId) {
      api(`/api/live/sessions/${encodeURIComponent(savedId)}`)
        .then(async (data) => {
          if (cancelled) return;

          sessionRef.current = data.session;
          setSession(data.session);
          setDetails(data);
          setCameraName(data.session.camera);
          setLocation(data.session.location);
          setModel(data.session.model);
          setIntervalInput(
            String(data.session.sampling_interval_seconds)
          );
          intervalRef.current =
            data.session.sampling_interval_seconds;

          if (data.session.status !== "stopped") {
            // A refreshed page must not pretend the webcam is
            // connected before camera permission is restored.
            const interrupted = await api(
              `/api/live/sessions/${encodeURIComponent(savedId)}/interrupt`,
              jsonPost({ reason: "browser_inactive" })
            );
            if (!cancelled) {
              sessionRef.current = interrupted;
              setSession(interrupted);
              setNotice(
                "Previous session restored. Reconnect the camera to resume."
              );
            }
          } else {
            sessionStorage.removeItem(SESSION_KEY);
          }
        })
        .catch(() => sessionStorage.removeItem(SESSION_KEY));
    }

    return () => {
      cancelled = true;
      streamRef.current?.getTracks().forEach((track) => track.stop());
    };
  }, []);

  useEffect(() => {
    const timer = window.setInterval(() => {
      const current = Date.now();
      setNow(current);

      const active = sessionRef.current;
      if (
        !active ||
        active.status === "stopped" ||
        !streamRef.current ||
        document.hidden ||
        stopPendingRef.current ||
        !nextCaptureRef.current ||
        current < nextCaptureRef.current
      ) return;

      const intervalMs = intervalRef.current * 1000;
      nextCaptureRef.current += intervalMs;

      while (nextCaptureRef.current <= current) {
        nextCaptureRef.current += intervalMs;
        logSkippedCapture("delayed_scheduler");
      }

      if (busyRef.current) {
        logSkippedCapture("qwen_busy");
      } else {
        void captureFunctionRef.current?.("automatic");
      }
    }, 500);

    const heartbeat = window.setInterval(async () => {
      const active = sessionRef.current;

      if (
        !active ||
        active.status === "stopped" ||
        !streamRef.current ||
        document.hidden
      ) return;

      try {
        const updated = await api(
          `/api/live/sessions/${encodeURIComponent(active.id)}/heartbeat`,
          { method: "POST" }
        );
        if (sessionRef.current?.id === active.id) {
          sessionRef.current = updated;
          setSession(updated);
        }
      } catch (err) {
        console.warn("Monitoring heartbeat failed:", err);
      }
    }, 15000);

    const visibilityChanged = () => {
      if (document.hidden) {
        if (!busyRef.current) {
          void markInterrupted("browser_inactive");
        }
      } else {
        nextCaptureRef.current =
          Date.now() + intervalRef.current * 1000;
      }
    };

    document.addEventListener("visibilitychange", visibilityChanged);

    return () => {
      clearInterval(timer);
      clearInterval(heartbeat);
      document.removeEventListener(
        "visibilitychange", visibilityChanged
      );
    };
  }, []);

  const nextCountdown =
    monitoring && cameraReady && nextCaptureRef.current
      ? Math.max(0, Math.ceil((nextCaptureRef.current - now) / 1000))
      : null;

  return (
    <section className="ppe-live-page">
      <div className="ppe-live-heading">
        <div>
          <h2>Live Camera Monitoring</h2>
          <p className="muted">
            Automated webcam sampling and PPE assessments
          </p>
        </div>
        <span className={`ppe-live-status ${session?.status || "idle"}`}>
          {session?.status === "running"
            ? "Monitoring"
            : session?.status === "interrupted"
              ? "Interrupted / Unverified"
              : "Not monitoring"}
        </span>
      </div>

      {error && <div className="ppe-live-error" role="alert">{error}</div>}
      {notice && <div className="ppe-live-notice" role="status">{notice}</div>}

      <div className="ppe-live-layout">
        <div className="panel ppe-live-video-panel">
          <div className="ppe-live-video-wrap">
            <video
              ref={videoRef}
              className="ppe-live-video"
              autoPlay
              muted
              playsInline
            />
            {!cameraReady && (
              <div className="ppe-live-placeholder">
                <span>◉</span>
                <strong>Webcam preview</strong>
                <small>Enable your camera to begin monitoring</small>
              </div>
            )}
            {cameraReady && (
              <span className="ppe-live-camera-tag">
                ● Camera connected
              </span>
            )}
          </div>

          <div className="ppe-live-two-stats">
            <div>
              <span>Last successful analysis</span>
              <strong>
                {displayTime(session?.last_successful_analysis_at)}
              </strong>
            </div>
            <div>
              <span>Next scheduled capture</span>
              <strong>
                {nextCountdown === null
                  ? "—"
                  : `${nextCountdown}s`}
              </strong>
            </div>
          </div>

          <div className="ppe-live-processing">
            <span>Frame processing</span>
            <strong>{busy ? "Analysing frame…" : "Ready / Idle"}</strong>
          </div>
        </div>

        <div className="panel ppe-live-control-panel">
          <h3>Monitoring Controls</h3>

          <label>
            Camera source
            <select
              value={deviceId}
              disabled={monitoring || busy || working}
              onChange={async (e) => {
                const id = e.target.value;

                if (!cameraReady) {
                  setDeviceId(id);
                  return;
                }

                try {
                  await openCamera(id);
                  setNotice("Camera source changed successfully.");
                } catch (err) {
                  setError("Camera switch failed: " + err.message);
                }
              }}
            >
              <option value="">Default camera</option>
              {devices.map((device, index) => (
                <option key={device.deviceId} value={device.deviceId}>
                  {device.label || `Camera ${index + 1}`}
                </option>
              ))}
            </select>
          </label>

          <button
            type="button"
            className="outline-button"
            disabled={busy || working || stopping}
            onClick={async () => {
              try {
                await refreshCameraDevices();
                setNotice("Camera sources refreshed.");
                setError("");
              } catch (err) {
                setError(err.message);
              }
            }}
          >
            Refresh Camera Sources
          </button>

          <div className="ppe-live-control-row">
            <label>
              Camera ID
              <input
                value={cameraName}
                maxLength={50}
                disabled={monitoring}
                onChange={(e) => setCameraName(e.target.value)}
              />
            </label>
            <LocationField value={location} onChange={setLocation} disabled={monitoring} active={active}/>
          </div>

          <label>
            Analysis model / simulation scenario
            <select
              value={monitoring ? session.model : model}
              disabled={monitoring}
              onChange={(e) => setModel(e.target.value)}
            >
              <optgroup label="Real AI">{models.map((name) => (
                <option key={name} value={name}>{name}</option>
              ))}</optgroup>
              {simulationModels.length > 0 && <optgroup label="Demo mode (not AI)">{simulationModels.map(name => <option key={name} value={name}>{name}</option>)}</optgroup>}
            </select>
          </label>

          {String(monitoring ? session?.model : model).startsWith("SIMULATION:") && <p className="analysis-error" role="status">DEMO MODE: captures are real, results are predefined. Select Simulation records to review them. Use approved test media only.</p>}
          <div className="ppe-live-interval">
            <label>
              Sampling interval (seconds)
              <input
                type="number"
                min="1"
                max="300"
                step="1"
                value={intervalInput}
                onChange={(e) => setIntervalInput(e.target.value)}
              />
            </label>
            <button type="button" className="outline-button"
              onClick={applyInterval}>
              Apply
            </button>
          </div>

          <div className="ppe-live-presets">
            <button type="button" className="outline-button"
              onClick={() => setIntervalInput("5")}>
              5s demo
            </button>
            <button type="button" className="outline-button"
              onClick={() => setIntervalInput("30")}>
              30s normal
            </button>
          </div>

          <div className="ppe-live-actions">
            <button
              type="button"
              className={cameraReady
                ? "outline-button ppe-live-camera-disable"
                : "outline-button"}
              disabled={working || busy || stopping || (monitoring && cameraReady)}
              onClick={async () => {
                if (cameraReady) {
                  closeCamera();
                  setError("");
                  setNotice("Camera disabled.");
                } else {
                  try {
                    await openCamera();
                    setNotice("Camera enabled.");
                  } catch (err) {
                    setError(err.message);
                  }
                }
              }}
            >
              {cameraReady ? "Disable Camera" : "Enable Camera"}
            </button>

            {!monitoring ? (
              <button type="button"
                onClick={startMonitoring}
                disabled={working || busy}>
                {working ? "Starting…" : "Start Monitoring"}
              </button>
            ) : (
              <button type="button" className="ppe-live-stop"
                onClick={stopMonitoring}
                disabled={stopping}>
                {stopping ? "Stopping…" : "Stop Monitoring"}
              </button>
            )}

            <button type="button" className="outline-button"
              disabled={!monitoring || !cameraReady || busy || working || stopping}
              onClick={() => void capture("manual")}>
              {busy ? "Analysing frame…" : "Capture & Analyse Now"}
            </button>
          </div>
        </div>
      </div>

      <div className="ppe-live-metrics">
        {[
          ["Frames analysed", stats.analysed_frames ?? 0],
          ["Flagged frames", stats.flagged_frames ?? 0],
          ["Episodes", stats.episode_count ?? 0],
          ["Average processing", displaySeconds(stats.average_processing_seconds)],
        ].map(([label, value]) => (
          <div className="panel ppe-live-metric" key={label}>
            <span>{label}</span>
            <strong>{value}</strong>
          </div>
        ))}
      </div>

      <div className="ppe-live-lower">
        <div className="panel">
          <h3>{currentResult?.simulated || String(session?.model || "").startsWith("SIMULATION:") ? "Latest SIMULATED assessment" : "Latest AI Assessment"}</h3>
          {currentResult ? (
            <>
              <span className={`ppe-live-result ${currentResult.overall_status}`}>
                {currentResult.overall_status.replaceAll("_", " ")}
              </span>
              <p className="muted">
                {currentResult.worker_count ?? 0} worker(s) ·
                {displaySeconds(currentResult.processing_seconds)}
              </p>
              <div className="ppe-live-ppe-values">
                {["helmet", "vest", "boots"].map((item) => (
                  <div key={item}>
                    <span>{item === "boots" ? footwearLabel(currentResult.ppe_config) : item}</span>
                    <strong>
                      {currentResult[`${item}_violation`] === "yes"
                        ? "Missing"
                        : currentResult[`${item}_violation`] === "no"
                          ? "No violation"
                          : currentResult[`${item}_violation`] === "not_assessed" ? "Not assessed" : "Unclear"}
                    </strong>
                  </div>
                ))}
              </div>
              {currentResult.evidence_url && (
                <img
                  className="ppe-live-evidence"
                  src={currentResult.evidence_url}
                  alt="Latest analysed webcam frame"
                />
              )}
            </>
          ) : <p className="muted">No frames analysed yet.</p>}
        </div>

        <div className="panel">
          <h3>Current Monitoring Session</h3>
          {session?.id && <PolicySummary config={policyOf(session)} heading="Session PPE requirements" />}
          <p className="muted">Session ID</p>
          <strong className="ppe-live-session-id">
            {session?.id || "No session started"}
          </strong>
          <p className="muted">
            Camera: {session?.camera || "—"} ·
            Location: {session?.location || "—"}
          </p>
          <div className="ppe-live-session-summary">
            <span>Failed analyses</span><strong>{stats.failed_frames ?? 0}</strong>
            <span>Unverified frames</span><strong>{stats.unverified_frames ?? 0}</strong>
            <span>Skipped captures (recent log)</span>
            <strong>{stats.skipped_captures_in_recent_events ?? 0}</strong>
          </div>
          <h4>Current Episode</h4>
          {activeEpisode ? (
            <div className="ppe-live-episode">
              <strong>Incident #{activeEpisode.id}</strong>
              <p>{activeEpisode.issue}</p>
              <small>
                Episode {activeEpisode.episode_id} ·
                {activeEpisode.episode_state}
              </small>
            </div>
          ) : (
            <p className="muted">No active PPE violation episode.</p>
          )}
          <button type="button" className="outline-button"
            onClick={() => onOpenIncidents?.(session?.model)}>
            Open Incident Management
          </button>
          <button type="button" className="outline-button"
            disabled={!session?.id}
            onClick={() => onOpenSession?.(session.id, session.model)}>
            View Session Details
          </button>
        </div>
      </div>
      <p className="muted ppe-live-disclaimer">
        AI assessments require human verification. A missing or unclear
        observation is not proof that a previous violation was corrected.
      </p>
    </section>
  );
}
