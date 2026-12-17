import { useEffect, useState } from 'react';
import './PPEConfiguration.css';

export const profiles = {
  construction: { helmet: true, vest: true, boots: true, footwear: 'safety' },
  demo: { helmet: true, vest: false, boots: true, footwear: 'enclosed' },
  laboratory: { helmet: false, vest: false, boots: true, footwear: 'enclosed' },
};
export const profileNames = { construction: 'Construction Site', demo: 'School Demonstration', laboratory: 'Laboratory (example)', custom: 'Custom' };
export function readPolicy(raw) {
  try { return typeof raw === 'string' ? JSON.parse(raw) : raw || null; } catch { return null; }
}
export function footwearLabel(raw) {
  const config = readPolicy(raw);
  return config?.footwear === 'enclosed' ? 'Enclosed footwear' : 'Boots (visual)';
}
export function policyOf(record) { return readPolicy(record?.ppe_config ?? record?.ppe_config_json); }
export function PolicySummary({ config: raw, heading = 'PPE requirements at detection' }) {
  const config = readPolicy(raw);
  return <section className="ppe-policy-summary" aria-label={heading}>
    <strong>{heading}</strong>
    {config ? <><span className="ppe-policy-profile">{profileNames[config.profile] || 'Custom'}</span>
      <div className="ppe-policy-chips">
        <span>Helmet: {config.helmet ? 'Required' : 'Not assessed'}</span>
        <span>Vest: {config.vest ? 'Required' : 'Not assessed'}</span>
        <span>Footwear: {config.boots ? (config.footwear === 'enclosed' ? 'Enclosed shoes' : 'Apparent work boots') : 'Not assessed'}</span>
      </div></> : <p className="muted">Legacy — configuration not recorded.</p>}
  </section>;
}
const fields = (data) => ({ helmet: data.helmet, vest: data.vest, boots: data.boots, footwear: data.footwear });
const profileFor = (data) => Object.keys(profiles).find(key => Object.keys(profiles[key]).every(field => profiles[key][field] === data[field])) || 'custom';
async function configRequest(init) {
  const response = await fetch('/api/ppe-config', init);
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) throw new Error(typeof data?.detail === 'string' ? data.detail : `Configuration request failed (${response.status}).`);
  return data;
}
export default function PPEConfiguration() {
  const [saved, setSaved] = useState(null);
  const [draft, setDraft] = useState(null);
  const [busy, setBusy] = useState(true);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  async function load() {
    setBusy(true); setError(''); setMessage('');
    try { const data = await configRequest(); setSaved(data); setDraft(fields(data)); }
    catch (err) { setError(err.message); } finally { setBusy(false); }
  }
  useEffect(() => { void load(); }, []);
  async function save(event) {
    event.preventDefault(); setBusy(true); setError(''); setMessage('');
    try {
      const data = await configRequest({ method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(draft) });
      setSaved(data); setDraft(fields(data)); setMessage('Configuration saved. New analyses at unregistered locations will use these requirements.');
    } catch (err) { setError(err.message); } finally { setBusy(false); }
  }
  const count = draft ? Number(draft.helmet) + Number(draft.vest) + Number(draft.boots) : 0;
  const dirty = draft && saved && Object.keys(draft).some(key => draft[key] !== saved[key]);
  return <section className="ppe-config-page">
    <div className="ppe-monitoring-heading"><div><p className="eyebrow">MONITORING SETTINGS</p><h2>PPE Configuration</h2><p className="muted">Choose the global fallback PPE requirements for new analyses and sessions at unregistered locations. Registered locations use their own settings.</p></div></div>
    {error && <p className="feedback" role="alert">{error}</p>}
    {!draft ? <div className="panel"><p>{busy ? 'Loading configuration…' : 'Settings unavailable.'}</p><button disabled={busy} onClick={load}>Retry</button></div> : <form className="panel ppe-config-form" onSubmit={save}>
      <PolicySummary config={saved} heading="Currently saved configuration" />
      <label className="ppe-config-select">Detection profile<select disabled={busy} value={profileFor(draft)} onChange={e => { if (profiles[e.target.value]) setDraft({...profiles[e.target.value]}); }}>
        {Object.entries(profileNames).map(([key, name]) => <option key={key} value={key} disabled={key === 'custom'}>{name}</option>)}
      </select></label>
      <p className="muted">Customize any preset using the controls below. Profiles are example rules, not official site safety standards.</p>
      {[['helmet', 'Safety Helmet', 'Require a visible safety helmet or hard hat.'], ['vest', 'Safety Vest', 'Require a high-visibility vest.'], ['boots', 'Protective Footwear', 'Choose the accepted type of footwear.']].map(([key, title, text]) => <label className="ppe-config-option" key={key}><span><strong>{title}</strong><small>{text}</small></span><input type="checkbox" checked={draft[key]} disabled={busy} onChange={e => setDraft(old => ({...old, [key]: e.target.checked}))}/></label>)}
      {draft.boots && <fieldset className="ppe-config-footwear" disabled={busy}><legend>Footwear compliance criteria</legend>
        <label><input type="radio" name="footwear" checked={draft.footwear === 'safety'} onChange={() => setDraft(old => ({...old, footwear: 'safety'}))}/> Apparent protective work boots (visual only)</label>
        <label><input type="radio" name="footwear" checked={draft.footwear === 'enclosed'} onChange={() => setDraft(old => ({...old, footwear: 'enclosed'}))}/> Any enclosed shoes</label>
        <p className="muted">Slippers, sandals, flip-flops and bare feet are violations when clearly visible. An image cannot certify safety footwear.</p></fieldset>}
      <div className="ppe-config-actions"><span>{count} of 3 requirements enabled</span><button type="button" className="outline-button" disabled={busy} onClick={() => setDraft({...profiles.construction})}>Construction defaults</button><button type="button" className="outline-button" disabled={busy || !dirty} onClick={() => setDraft(fields(saved))}>Discard changes</button><button disabled={busy || !dirty || !count} type="submit">{busy ? 'Saving…' : 'Save configuration'}</button></div>
      {!count && <p role="alert">Select at least one requirement.</p>}
      {message && <p role="status" className="feedback">{message}</p>}
      <p className="muted">Existing records and active video/live sessions keep their original configuration. Disabled PPE is not assessed or counted as compliant.</p>
    </form>}
  </section>;
}
