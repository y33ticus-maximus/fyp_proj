"""Offline simulation integration: same persistence path, isolated data view."""
from io import BytesIO
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
import pytest
import main
from evidence_store import EvidenceStore
from live_sessions import install_live_session_routes
from live_frames import install_live_frame_routes
from ppe_config import DEFAULT, PPEConfig
from simulation import MODELS, response
from storage import PPEStore
from telegram_notifier import TelegramIncidentNotifier


def image():
    b = BytesIO(); Image.new('RGB', (24, 24), 'white').save(b, 'PNG')
    return {'file': ('test.png', b.getvalue(), 'image/png')}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('AWS_ENDPOINT_URL_S3', raising=False)
    store = PPEStore(tmp_path / 'test.sqlite3')
    evidence = EvidenceStore(tmp_path / 'evidence')
    monkeypatch.setattr(main, 'STORE', store)
    monkeypatch.setattr(main, 'OLLAMA_BASE_URL', '')
    monkeypatch.setattr(main, 'EVIDENCE_DIR', evidence.folder)
    monkeypatch.setattr(main, 'EVIDENCE_STORE', evidence)
    return TestClient(main.app), store, evidence


def test_upload_without_ollama_and_real_separation(setup):
    c, store, evidence = setup
    assert c.get('/api/models').json()['simulation_models'] == MODELS
    assert c.post('/api/analyze', files=image(), data={'model': main.ALLOWED_MODELS[0]}).status_code == 503
    assert c.post('/api/analyze', files=image(), data={'model':'SIMULATION: invalid'}).status_code == 400
    store.create_location('Workshop', DEFAULT)
    result = c.post('/api/analyze', files=image(), data={'model':'SIMULATION: Unsuitable footwear', 'location':'Workshop'})
    assert result.status_code == 200, result.text
    d = result.json()
    assert d['simulated'] and d['overall_status']=='violation' and d['vest_violation']=='not_assessed'
    assert d['incident_id'] and d['ppe_config']==DEFAULT
    assert c.get(d['evidence_url']).status_code==200
    assert c.get('/api/state').json()['items']==[]
    assert c.get('/api/state?source=simulation').json()['items'][0]['simulated']
    assert c.get('/api/analytics?period=all').json()['summary']['total']==0
    assert c.get('/api/analytics?period=all&source=simulation').json()['summary']['total']==1
    assert store.list_locations()['locations'][0]['stats']['analyses']==0
    assert PPEStore(store.path).state('simulation')['statistics']['incidents']==1


def test_disabled_item_and_video_namespace(setup):
    c, store, _ = setup
    data={'model':'SIMULATION: Missing vest', 'video_session_id':'video1', 'video_name':'test.mp4', 'video_timestamp_seconds':0}
    d=c.post('/api/analyze',files=image(),data=data).json()
    assert d['overall_status']=='compliant' and d['vest_violation']=='not_assessed' and d['incident_id'] is None
    # A different synthetic scenario is a separate video run; no mixed incident.
    data['model']='SIMULATION: Missing helmet'
    d=c.post('/api/analyze',files=image(),data=data).json()
    assert d['overall_status']=='violation' and d['incident_id']
    with store.connect() as conn:
        assert conn.execute('SELECT COUNT(DISTINCT video_session_id) FROM analyses').fetchone()[0]==2
    assert c.post('/api/analyze',files=image(),data={**data,'video_session_id':'simulation:reserved'}).status_code==400


def test_live_cycle_and_location_lock(setup):
    _, store, evidence = setup
    app=FastAPI()
    install_live_session_routes(app,store,main.ALLOWED_MODELS)
    install_live_frame_routes(app,store,main.ALLOWED_MODELS,'',2,main.PROMPT,main.normalise_image,main.extract_response,main.validated_overall_status,evidence.folder,evidence_store=evidence)
    c=TestClient(app)
    item=store.create_location('Lab',DEFAULT)
    start=c.post('/api/live/sessions',json={'camera':'CAM-TEST','location':'Lab','model':'SIMULATION: Cycle','sampling_interval_seconds':5})
    assert start.status_code==200,start.text
    session=start.json()['session']; sid=session['id']
    store.update_location(item['id'],PPEConfig(helmet=False,vest=True,boots=False,footwear='enclosed').snapshot())
    results=[]
    for _ in range(6):
        r=c.post(f'/api/live/sessions/{sid}/frames',files=image())
        assert r.status_code==200,r.text
        results.append(r.json())
    assert [r['overall_status'] for r in results]==['compliant','violation','violation','compliant','compliant','compliant']
    assert all(r['simulated'] and r['ppe_config']==DEFAULT for r in results)
    assert results[1]['incident_id']==results[2]['incident_id']
    assert c.get('/api/live/sessions').json()['sessions']==[]
    assert c.get('/api/live/sessions?source=simulation').json()['sessions'][0]['id']==sid
    assert store.state()['statistics']['analyses']==0
    assert store.state('simulation')['statistics']['analyses']==6
    assert store.incident_for_report(results[1]['incident_id'])['source']=='Simulation'


def test_telegram_never_queues_simulation(setup,monkeypatch):
    c, store, evidence=setup
    monkeypatch.setenv('TELEGRAM_ENABLED','true')
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN','fake')
    monkeypatch.setenv('TELEGRAM_CHAT_ID','123')
    notifier=TelegramIncidentNotifier(store.path,evidence.folder)
    notifier._configure()
    sim=c.post('/api/analyze',files=image(),data={'model':'SIMULATION: Missing helmet'}).json()['incident_id']
    real=store.save_analysis({'model':'real-model','overall_status':'violation','worker_count':1,'helmet_violation':'yes','vest_violation':'no','boots_violation':'no'})['incident_id']
    with store.connect() as conn:
        assert conn.execute('SELECT incident_id FROM telegram_alert_outbox').fetchone()[0]==real
        assert conn.execute('SELECT COUNT(*) FROM telegram_alert_outbox').fetchone()[0]==1
        # Defence in depth: even a stray manual queue entry cannot be delivered.
        conn.execute('INSERT INTO telegram_alert_outbox(incident_id) VALUES (?)',(sim,))
    assert notifier._claim()['incident_id']==real
    assert notifier._claim() is None
    with store.connect() as conn:
        assert conn.execute('SELECT status FROM telegram_alert_outbox WHERE incident_id=?',(sim,)).fetchone()[0]=='skipped'
    c.post('/api/notifications/mark-all-read?source=simulation')
    assert store.state('simulation')['notifications'][0]['read']
    assert not store.state()['notifications'][0]['read']


def test_cleanup_removes_only_simulated_records_and_exclusive_evidence(setup):
    c, store, evidence = setup
    real = store.save_analysis({'model':'real-model','overall_status':'violation','worker_count':1,'helmet_violation':'yes','vest_violation':'no','boots_violation':'no','location':'Workshop'})['incident_id']
    location = store.create_location('Workshop', DEFAULT)
    shared = c.post('/api/analyze', files=image(), data={'model':'SIMULATION: Missing helmet','location':'Workshop'}).json()
    exclusive = c.post('/api/analyze', files=image(), data={'model':'SIMULATION: Unsuitable footwear','location':'Workshop','video_session_id':'vid','video_name':'test.mp4','video_timestamp_seconds':0}).json()
    with store.connect() as conn:
        conn.execute('UPDATE incidents SET evidence_url=? WHERE id=?',(shared['evidence_url'],real))
    assert c.post('/api/simulation/clear',json={'confirmation':'wrong'}).status_code==422
    result=c.post('/api/simulation/clear',json={'confirmation':'CLEAR SIMULATION DATA'})
    assert result.status_code==200,result.text
    assert result.json()['deleted']['analyses']==2
    assert result.json()['deleted']['incidents']==2
    assert result.json()['evidence_removed']==1
    assert store.state('simulation')['items']==[]
    assert store.state('real')['items'][0]['id']==real
    assert store.list_locations()['locations'][0]['id']==location['id']
    assert c.get(shared['evidence_url']).status_code==200
    assert c.get(exclusive['evidence_url']).status_code==404
    assert c.post('/api/simulation/clear',json={'confirmation':'CLEAR SIMULATION DATA'}).json()['deleted']['analyses']==0


def test_cleanup_refuses_running_sessions_and_preserves_real_sessions(setup):
    c, store, evidence=setup
    app=FastAPI()
    install_live_session_routes(app,store,main.ALLOWED_MODELS)
    live=TestClient(app)
    def start(model):
        return live.post('/api/live/sessions',json={'camera':'CAM-SIM' if model.startswith('SIMULATION:') else 'CAM-REAL','location':'Lab','model':model,'sampling_interval_seconds':5}).json()['session']['id']
    sim=start('SIMULATION: Cycle')
    real=start(main.ALLOWED_MODELS[0])
    assert c.post('/api/simulation/clear',json={'confirmation':'CLEAR SIMULATION DATA'}).status_code==409
    with store.connect() as conn:
        conn.execute("UPDATE monitoring_sessions SET status='stopped' WHERE id=?",(sim,))
    assert c.post('/api/simulation/clear',json={'confirmation':'CLEAR SIMULATION DATA'}).json()['deleted']['monitoring_sessions']==1
    with store.connect() as conn:
        assert conn.execute('SELECT id FROM monitoring_sessions').fetchone()[0]==real
        assert conn.execute('SELECT COUNT(*) FROM session_events WHERE monitoring_session_id=?',(sim,)).fetchone()[0]==0



def test_cleanup_refuses_interrupted_session_until_explicitly_stopped(setup):
    c, store, _ = setup
    app = FastAPI()
    install_live_session_routes(app, store, main.ALLOWED_MODELS)
    live = TestClient(app)
    started = live.post('/api/live/sessions', json={
        'camera': 'CAM-SIM', 'location': 'Lab',
        'model': 'SIMULATION: Cycle', 'sampling_interval_seconds': 5,
    })
    assert started.status_code == 200, started.text
    sid = started.json()['session']['id']
    url = f'/api/live/sessions/{sid}'
    interrupted = live.post(url + '/interrupt', json={'reason': 'browser_inactive'})
    assert interrupted.status_code == 200, interrupted.text
    assert interrupted.json()['status'] == 'interrupted'
    payload = {'confirmation': 'CLEAR SIMULATION DATA'}
    result = c.post('/api/simulation/clear', json=payload)
    assert result.status_code == 409, result.text
    assert live.get(url).json()['session']['status'] == 'interrupted'
    stopped = live.post(url + '/stop')
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()['status'] == 'stopped'
    result = c.post('/api/simulation/clear', json=payload)
    assert result.status_code == 200, result.text
    assert result.json()['deleted']['monitoring_sessions'] == 1


def test_cleanup_refuses_mixed_source_references(setup):
    c, store, _=setup
    sim=c.post('/api/analyze',files=image(),data={'model':'SIMULATION: Missing helmet'}).json()['incident_id']
    store.save_analysis({'model':'real-model','overall_status':'compliant','worker_count':1,'helmet_violation':'no','vest_violation':'no','boots_violation':'no'})
    with store.connect() as conn:
        conn.execute("UPDATE analyses SET incident_id=? WHERE model='real-model'",(sim,))
    assert c.post('/api/simulation/clear',json={'confirmation':'CLEAR SIMULATION DATA'}).status_code==409
    assert len(store.state('simulation')['items'])==1


def test_simulation_report_wording(setup):
    fitz = pytest.importorskip('fitz')  # Optional PDF text inspection, no runtime dependency.
    c, store, evidence = setup
    result = c.post('/api/analyze', files=image(), data={'model':'SIMULATION: Missing helmet'}).json()
    incident_id = result['incident_id']
    frames = store.incident_analyses(incident_id)
    report = c.post(f'/api/incidents/{incident_id}/summary-report',json={'analysis_ids':[frames[0]['id']]})
    assert report.status_code==200,report.text
    with fitz.open(stream=report.content,filetype='pdf') as pdf:
        text=' '.join(page.get_text() for page in pdf)
        assert 'Simulated PPE findings' in text and 'Simulated outcome:' in text and 'Test human verification' in text
        assert all('SIMULATION | PPE Incident' in page.get_text() for page in pdf)
    from session_reporting import install_session_report_routes
    app=FastAPI()
    install_live_session_routes(app,store,main.ALLOWED_MODELS)
    install_live_frame_routes(app,store,main.ALLOWED_MODELS,'',2,main.PROMPT,main.normalise_image,main.extract_response,main.validated_overall_status,evidence.folder,evidence_store=evidence)
    install_session_report_routes(app,store,evidence.folder)
    live=TestClient(app)
    sid=live.post('/api/live/sessions',json={'camera':'CAM-REPORT','location':'Lab','model':'SIMULATION: Cycle','sampling_interval_seconds':5}).json()['session']['id']
    for _ in range(2):
        assert live.post(f'/api/live/sessions/{sid}/frames',files=image()).status_code==200
    options=live.get(f'/api/live/sessions/{sid}/report-options').json()
    report=live.post(f'/api/live/sessions/{sid}/summary-report',json={'analysis_ids':options['recommendedIds']})
    assert report.status_code==200,report.text
    with fitz.open(stream=report.content,filetype='pdf') as pdf:
        text=' '.join(page.get_text() for page in pdf)
        assert 'Simulated workflow results' in text and 'Simulated outcome:' in text
        assert all('SIMULATION | PPE Monitoring' in page.get_text() for page in pdf)
