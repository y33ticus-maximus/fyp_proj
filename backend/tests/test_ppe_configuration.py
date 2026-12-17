import json
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError

import main
from ppe_config import PPEConfig, DEFAULT, build_prompt, classify, decode
from storage import PPEStore, utc_now
from live_sessions import LiveSessions
from live_frames import LiveFrameStore

CONSTRUCTION = PPEConfig(helmet=True, vest=True, boots=True, footwear='safety').snapshot()
DEMO = dict(DEFAULT)

@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    return PPEStore(tmp_path / 'policy.sqlite3')

def sample(config=None, **changes):
    result = dict(model='qwen3.8:27b', overall_status='violation', worker_count=1,
                  helmet_violation='yes', vest_violation='no', boots_violation='no',
                  workers=[dict(position='left', helmet='missing', vest='worn', boots='worn')])
    if config is not None:
        result['ppe_config'] = config
    result.update(changes)
    return result

def test_settings_persist_and_validation(store):
    assert store.get_ppe_config() == DEMO
    store.set_ppe_config(CONSTRUCTION)
    assert PPEStore(store.path).get_ppe_config() == CONSTRUCTION
    with pytest.raises(ValidationError):
        PPEConfig(helmet=False, vest=False, boots=False, footwear='enclosed')
    with pytest.raises(ValidationError):
        PPEConfig(helmet='true', vest=False, boots=True, footwear='enclosed')

def test_disabled_ppe_never_counts_even_if_model_reports_missing():
    parsed = main.PPEOutput.model_validate(dict(worker_count=1, workers=[dict(position='left', helmet='worn', vest='missing', boots='worn')], helmet_violation='no', vest_violation='yes', boots_violation='no'))
    status, warnings, flags, workers = classify(parsed, DEMO, main.validated_overall_status)
    assert status == 'compliant' and not warnings
    assert flags['vest_violation'] == workers[0]['vest'] == 'not_assessed'
    assert classify(parsed, CONSTRUCTION, main.validated_overall_status)[0] == 'violation'
    assert 'slippers' in build_prompt(DEMO).lower()
    assert 'NOT ASSESSED' in build_prompt(DEMO)
    assert 'ordinary closed shoes are ambiguous' in build_prompt(CONSTRUCTION).lower()

def test_snapshot_preserves_legacy_and_new_incidents(store):
    old = store.save_analysis(sample())['incident_id']
    new = store.save_analysis(sample(DEMO, vest_violation='not_assessed', workers=[dict(position='left', helmet='missing', vest='not_assessed', boots='worn')]))['incident_id']
    store.set_ppe_config(CONSTRUCTION)
    restarted = PPEStore(store.path)
    items = {item['id']: item for item in restarted.state()['items']}
    assert items[old]['ppe_config'] is None
    assert items[old]['vestViolation'] == 'no'
    assert items[new]['ppe_config'] == DEMO
    assert items[new]['vestViolation'] == 'not_assessed'
    assert restarted.incident_analyses(new)[0]['workers'][0]['vest'] == 'not_assessed'
    assert restarted.analytics('all', policy='demo')['summary']['total'] == 1
    assert restarted.analytics('all', policy='legacy')['summary']['total'] == 1
    assert restarted.analytics('all', policy='construction')['summary']['total'] == 0

def test_video_policy_and_grouped_flags_are_locked(store):
    config = store.analysis_config('video-1')
    store.save_analysis(sample(config, vest_violation='not_assessed'), video_session_id='video-1')
    store.set_ppe_config(CONSTRUCTION)
    assert store.analysis_config('video-1') == DEMO
    assert store.analysis_config('video-2') == CONSTRUCTION
    second = store.save_analysis(sample(config, helmet_violation='no', vest_violation='not_assessed', boots_violation='yes'), video_session_id='video-1')
    item = store.incident_for_report(second['incident_id'])
    assert decode(item['ppe_config_json']) == DEMO
    assert item['vest_violation'] == 'not_assessed'
    assert item['helmet_violation'] == item['boots_violation'] == 'yes'
    store.save_analysis(sample(), video_session_id='legacy-video')
    with pytest.raises(ValueError):
        store.analysis_config('legacy-video')

def test_live_policy_is_locked(store):
    sessions = LiveSessions(store)
    frames = LiveFrameStore(store)
    session = sessions.start('test-camera', 'test', 'qwen3.8:27b', 5)['session']
    assert decode(session['ppe_config_json']) == DEMO
    store.set_ppe_config(CONSTRUCTION)
    result = sample(DEMO, vest_violation='not_assessed')
    record = frames.record(session['id'], result, utc_now())
    assert decode(store.incident_for_report(record['incident_id'])['ppe_config_json']) == DEMO
    assert decode(sessions.details(session['id'])['frames'][0]['ppe_config_json']) == DEMO
    assert decode(sessions.start('camera-two', 'test', 'qwen3.8:27b', 5)['session']['ppe_config_json']) == CONSTRUCTION

def test_api_settings_and_mocked_inference(store, monkeypatch, tmp_path):
    monkeypatch.setattr(main, 'STORE', store)
    monkeypatch.setattr(main, 'OLLAMA_BASE_URL', 'http://fake-ollama')
    monkeypatch.setattr(main, 'EVIDENCE_DIR', tmp_path)
    client = TestClient(main.app)
    assert client.get('/api/ppe-config').json() == DEMO
    assert client.put('/api/ppe-config', json={'helmet': False, 'vest': False, 'boots': False, 'footwear': 'enclosed'}).status_code == 422
    assert client.put('/api/ppe-config', json={'helmet': True}).status_code == 422
    assert client.put('/api/ppe-config', json={k: DEMO[k] for k in ('helmet', 'vest', 'boots', 'footwear')}).status_code == 200
    answer = sample(None, helmet_violation='no', vest_violation='yes', boots_violation='yes', workers=[dict(position='left', helmet='worn', vest='missing', boots='missing')])
    def handler(request):
        payload = json.loads(request.content)
        assert 'slippers' in payload['messages'][0]['content'].lower()
        return httpx.Response(200, json={'message': {'content': json.dumps(answer)}})
    real_client = httpx.Client
    monkeypatch.setattr(main.httpx, 'Client', lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    image = BytesIO()
    Image.new('RGB', (20, 20), 'white').save(image, 'PNG')
    response = client.post('/api/analyze', data={'model':main.ALLOWED_MODELS[0]}, files={'file':('test.png', image.getvalue(), 'image/png')})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data['overall_status'] == 'violation'
    assert data['boots_violation'] == 'yes' and data['vest_violation'] == 'not_assessed'
    assert data['ppe_config'] == DEMO
    assert client.get('/api/state').json()['items'][0]['ppe_config'] == DEMO
    assert client.get('/api/analytics?period=all&policy=demo').json()['summary']['total'] == 1

def test_additive_migration_of_existing_database(store):
    existing = store.save_analysis(sample())['incident_id']
    session = LiveSessions(store).start('old-camera', 'test', 'qwen3.8:27b', 5)['session']['id']
    # Reconstruct the pre-feature schema on an isolated test copy.
    with store.connect() as conn:
        for table in ('incidents', 'analyses', 'monitoring_sessions'):
            conn.execute(f'ALTER TABLE {table} DROP COLUMN ppe_config_json')
        conn.execute('DROP TABLE ppe_settings')
        conn.execute('DROP TABLE ppe_video_policies')
    upgraded = PPEStore(store.path)
    assert upgraded.incident_for_report(existing)['ppe_config_json'] is None
    assert upgraded.incident_for_report(existing)['helmet_violation'] == 'yes'
    assert upgraded.incident_analyses(existing)[0]['ppe_config'] is None
    assert LiveSessions(upgraded).details(session)['session']['ppe_config_json'] is None
    assert upgraded.get_ppe_config() == DEMO
