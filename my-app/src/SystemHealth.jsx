import { useEffect, useRef, useState } from 'react';
import './SystemHealthLocations.css';

const services = [['backend','Backend API'], ['database','Database'], ['storage','Evidence storage'], ['ollama','Ollama AI server']];
const labels = {online:'Online', limited:'Limited', unavailable:'Unavailable', not_configured:'Not configured', unknown:'Not checked'};
export default function SystemHealth() {
  const [data, setData] = useState(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const requestRef = useRef(null);
  async function refresh() {
    requestRef.current?.abort();
    const controller = new AbortController(); requestRef.current = controller;
    const timeout = setTimeout(() => controller.abort(), 30000);
    setBusy(true); setError(''); setData(null);
    try {
      const response = await fetch('/api/system-health', {signal: controller.signal, cache:'no-store'});
      if (!response.ok) throw new Error(`Health endpoint returned HTTP ${response.status}.`);
      const result = await response.json();
      if (!result?.checks?.backend) throw new Error('Invalid health response. Check backend deployment.');
      if (requestRef.current === controller) setData(result);
    } catch (err) {
      if (requestRef.current === controller) setError(err.name === 'AbortError' ? 'Health check timed out. Render may be starting; retry.' : err.message);
    } finally {
      clearTimeout(timeout);
      if (requestRef.current === controller) setBusy(false);
    }
  }
  useEffect(() => { void refresh(); return () => {const controller = requestRef.current; requestRef.current = null; controller?.abort();}; }, []);
  return <section className="panel ppe-system-health" aria-label="System health">
    <div className="ppe-service-header"><div><span className="ppe-section-kicker">CONNECTIVITY</span><h2>System health</h2><p className="muted">Live connectivity checks from the backend. No AI inference or cloud evidence writes.</p></div>
      <button className="outline-button" type="button" disabled={busy} onClick={refresh}>{busy ? 'Checking…' : 'Refresh'}</button></div>
    {error && <p className="feedback" role="alert">{error} Other services cannot be verified until the backend responds.</p>}
    <div className="ppe-service-grid">
      {services.map(([key, name]) => {
        const check = data?.checks?.[key]; const status = check?.status || 'unknown';
        return <div className="ppe-service-tile" key={key}>
          <div className="ppe-service-row"><strong>{name}</strong><span className={`ppe-health-label ppe-health-${status}`}><i aria-hidden="true"/>{busy ? 'Checking…' : labels[status] || 'Unknown'}</span></div>
          {check?.mode && <span className="ppe-service-mode">{check.mode}</span>}
          <small>{check?.detail || (busy ? 'Waiting for response.' : 'No verified result.')}</small>
          {Number.isFinite(check?.latency_ms) && <small>{check.latency_ms} ms check</small>}
          {key === 'ollama' && !!check?.available_models?.length && <small>Available: {check.available_models.join(', ')}</small>}
          {key === 'ollama' && !!check?.missing_models?.length && <small>Missing: {check.missing_models.join(', ')}</small>}
        </div>;
      })}
    </div>
    <div className="ppe-health-footer muted">{data?.checked_at ? `Last checked: ${new Date(data.checked_at).toLocaleString()}` : 'No completed check yet.'} · Refresh manually when needed.</div>
  </section>;
}
