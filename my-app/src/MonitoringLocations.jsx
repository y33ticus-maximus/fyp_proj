import { useEffect, useId, useState } from 'react';
import { PolicySummary, profiles, profileNames } from './PPEConfiguration';
import './SystemHealthLocations.css';

const fields = config => ({helmet:config.helmet, vest:config.vest, boots:config.boots, footwear:config.footwear});
const profileFor = config => Object.keys(profiles).find(key => Object.keys(profiles[key]).every(field => profiles[key][field] === config[field])) || 'custom';
const keyFor = name => name.trim().toLowerCase();
async function request(path='/api/locations', init) {
  const response = await fetch(path, init);
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) throw new Error(typeof data?.detail === 'string' ? data.detail : `Location request failed (HTTP ${response.status}).`);
  return data;
}
function putBody(method, body) {return {method, headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)};}

// Shared field for image/video and live camera. Existing free-text locations
// remain usable; named locations are selected explicitly via a native select.
export function LocationField({value, onChange, disabled=false, active=true, className=''}) {
  const id = useId(); const [data,setData] = useState(null); const [error,setError] = useState('');
  useEffect(() => {
    if (!active) return;
    const controller = new AbortController(); setError(''); setData(null);
    request('/api/locations', {signal:controller.signal}).then(result => {if (!controller.signal.aborted) setData(result);}).catch(err => {if (!controller.signal.aborted) setError(err.message);});
    return () => controller.abort();
  }, [active]);
  const locations = data?.locations || [];
  const selected = locations.find(item => keyFor(item.name) === keyFor(value));
  const policy = selected?.config || data?.default_config;
  return <div className={`ppe-location-field ${className}`}>
    <label htmlFor={`${id}-select`}>Location</label>
    <select id={`${id}-select`} value={selected?.id || ''} disabled={disabled} onChange={event => onChange(locations.find(item => item.id === event.target.value)?.name || '')}>
      <option value="">Other / enter manually</option>
      {locations.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
    </select>
    {!selected && <input aria-label="Manual location name" maxLength={100} value={value} disabled={disabled} onChange={event => onChange(event.target.value)} placeholder="Enter location name"/>}
    {!disabled && <small className="muted">{error ? 'Location list unavailable. The backend will resolve the entered name.' : policy ? `${selected ? 'Location profile' : 'Global fallback'}: ${profileNames[policy.profile] || 'Custom'}` : 'Loading location profiles…'}</small>}
    {disabled && <small className="muted">Location locked while processing.</small>}
  </div>;
}

export default function MonitoringLocations() {
  const [data,setData] = useState(null); const [draft,setDraft] = useState(null);
  const [busy,setBusy] = useState(false); const [error,setError] = useState(''); const [message,setMessage] = useState('');
  async function load() {
    setBusy(true); setError('');
    try {const result = await request(); if (!Array.isArray(result.locations) || !result.default_config) throw new Error('Invalid location response.'); setData(result);}
    catch (err) {setError(err.message);} finally {setBusy(false);}
  }
  useEffect(() => {void load();}, []);
  function start(item) {setMessage(''); setError(''); setDraft(item ? {id:item.id, name:item.name, config:fields(item.config)} : {id:null,name:'',config:fields(data.default_config)});}
  async function save(event) {
    event.preventDefault(); setBusy(true); setError(''); setMessage('');
    try {
      const result = draft.id ? await request(`/api/locations/${encodeURIComponent(draft.id)}`, putBody('PUT',draft.config)) : await request('/api/locations',putBody('POST',{name:draft.name.trim(),config:draft.config}));
      setDraft(null); setMessage(`${result.name} saved. New analyses and sessions will use this location profile.`);
      await load();
    } catch (err) {setError(err.message);} finally {setBusy(false);}
  }
  const count = draft ? ['helmet','vest','boots'].filter(item => draft.config[item]).length : 0;
  const update = changes => setDraft(old => ({...old,config:{...old.config,...changes}}));
  return <section className="ppe-config-page ppe-locations-page">
    <div className="ppe-service-header"><div><p className="eyebrow">MONITORING SETTINGS</p><h2>Monitoring Locations</h2><p className="muted">Set independent PPE requirements for each registered work area.</p></div><div className="ppe-service-actions"><button type="button" className="outline-button" onClick={load} disabled={busy}>Refresh</button><button type="button" onClick={() => start(null)} disabled={busy || !data || !!draft}>+ Add location</button></div></div>
    {error && <p className="feedback" role="alert">{error}</p>}{message && <p className="feedback" role="status">{message}</p>}
    {draft && <form className="panel ppe-config-form" onSubmit={save}>
      <h2>{draft.id ? 'Edit location PPE requirements' : 'Create monitoring location'}</h2>
      <label className="ppe-config-select">Location name<input value={draft.name} required maxLength={100} disabled={busy || !!draft.id} onChange={event => setDraft(old => ({...old,name:event.target.value}))}/></label>
      <p className="muted">Names remain fixed to preserve incident and session history. Choose an existing name to edit its policy rather than creating a duplicate.</p>
      <label className="ppe-config-select">Detection profile<select value={profileFor(draft.config)} disabled={busy} onChange={event => {if (profiles[event.target.value]) update(profiles[event.target.value]);}}>{Object.entries(profileNames).map(([id,name]) => <option key={id} value={id} disabled={id==='custom'}>{name}</option>)}</select></label>
      {['helmet','vest','boots'].map((id,i) => <label key={id} className="ppe-config-option"><strong>{['Safety helmet','Safety vest','Protective footwear'][i]}</strong><input type="checkbox" disabled={busy} checked={draft.config[id]} onChange={event => update({[id]:event.target.checked})}/></label>)}
      {draft.config.boots && <fieldset className="ppe-config-footwear" disabled={busy}><legend>Footwear criteria</legend><label><input name="location-footwear" type="radio" checked={draft.config.footwear==='safety'} onChange={() => update({footwear:'safety'})}/> Apparent protective work boots (visual only)</label><label><input name="location-footwear" type="radio" checked={draft.config.footwear==='enclosed'} onChange={() => update({footwear:'enclosed'})}/> Any enclosed shoes</label></fieldset>}
      <div className="ppe-config-actions"><span>{count} of 3 requirements enabled</span><button type="button" className="outline-button" disabled={busy} onClick={() => setDraft(null)}>Cancel</button><button type="submit" disabled={busy || !count || !draft.name.trim()}>{busy ? 'Saving…' : 'Save location'}</button></div>
    </form>}
    {data && <><section className="panel"><PolicySummary config={data.default_config} heading="Global fallback for unregistered locations"/><p className="muted">Edit the fallback on the PPE Configuration page. Registered locations override it for new analyses and sessions only.</p></section>
      <p className="muted">All-time real AI statistics (simulation excluded) by location name (case-insensitive). Compliance is model-reported among decisive predictions, including different historical policies; not a verified safety rate.</p>
      <div className="ppe-locations-grid">{data.locations.map(item => <article className="panel ppe-location-card" key={item.id}>
        <div className="ppe-service-header"><h2>{item.name}</h2><button type="button" className="outline-button" disabled={busy || !!draft} onClick={() => start(item)}>Edit</button></div>
        <PolicySummary config={item.config} heading="Current location profile"/>
        <div className="ppe-location-stats">{[['Analyses',item.stats.analyses],['Incidents',item.stats.incidents],['Model compliance',item.stats.compliance_rate == null ? '—' : `${item.stats.compliance_rate}%`]].map(([label,value]) => <div key={label}><small>{label}</small><strong>{value}</strong></div>)}</div>
      </article>)}</div>
      {!data.locations.length && <section className="panel"><h2>No registered locations yet</h2><p className="muted">Add a location, then select it in AI analysis or Live Camera. Your existing free-text location history remains available.</p></section>}
    </>}
    {!data && !error && <p role="status">Loading locations…</p>}
  </section>;
}
