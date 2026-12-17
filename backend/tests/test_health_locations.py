from io import BytesIO
import json
import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import main
import system_health as health
from evidence_store import EvidenceStore
from live_sessions import LiveSessions
from ppe_config import DEFAULT, PPEConfig, decode
from storage import PPEStore

CONSTRUCTION = PPEConfig(helmet=True, vest=True, boots=True, footwear='safety').snapshot()
LAB = PPEConfig(helmet=False, vest=False, boots=True, footwear='enclosed').snapshot()


def policy_fields(config):
    return {k: config[k] for k in ('helmet','vest','boots','footwear')}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    return PPEStore(tmp_path / 'health_locations.sqlite3')


def test_location_policies_and_persistence(store):
    first = store.create_location('School Workshop', CONSTRUCTION)
    store.create_location('Lab', LAB)
    assert store.resolve_location(' school WORKSHOP ') == ('School Workshop', CONSTRUCTION)
    assert store.resolve_location('Unknown') == ('Unknown', DEFAULT)
    store.set_ppe_config(LAB)
    assert store.resolve_location('School Workshop')[1] == CONSTRUCTION
    assert store.resolve_location('Unknown')[1] == LAB
    with pytest.raises(ValueError):
        store.create_location('school workshop', LAB)
    assert store.update_location(first['id'], DEFAULT)['config'] == DEFAULT
    assert store.update_location('not-found', DEFAULT) is None
    restarted = PPEStore(store.path)
    assert restarted.resolve_location('School Workshop')[1] == DEFAULT
    assert restarted.resolve_location('Lab')[1] == LAB
    assert len(restarted.list_locations()['locations']) == 2


def test_video_and_live_location_policy_locking(store):
    item = store.create_location('Workshop', CONSTRUCTION)
    assert store.analysis_context('video-a', 'workshop') == ('Workshop', CONSTRUCTION)
    sessions = LiveSessions(store)
    first = sessions.start('camera-a', 'workshop', 'qwen3.8:27b', 5)['session']
    assert first['location'] == 'Workshop'
    assert decode(first['ppe_config_json']) == CONSTRUCTION
    store.update_location(item['id'], LAB)
    assert store.analysis_context('video-a', 'Workshop') == ('Workshop', CONSTRUCTION)
    with pytest.raises(ValueError):
        store.analysis_context('video-a', 'Other location')
    assert store.analysis_context('video-b', 'Workshop') == ('Workshop', LAB)
    assert decode(sessions.details(first['id'])['session']['ppe_config_json']) == CONSTRUCTION
    assert decode(sessions.start('camera-b', 'Workshop', 'qwen3.8:27b', 5)['session']['ppe_config_json']) == LAB


def sample(location, status='violation', config=None):
    return {'model':'qwen3.8:27b','overall_status':status,'worker_count':1,
            'helmet_violation':'yes' if status=='violation' else 'no',
            'vest_violation':'no','boots_violation':'no','location':location,'ppe_config':config}


def test_existing_records_and_location_metrics(store):
    old = store.save_analysis(sample('workshop'))['incident_id']
    item = store.create_location('Workshop', CONSTRUCTION)
    store.save_analysis(sample('Workshop','compliant',CONSTRUCTION))
    store.save_analysis(sample('Workshop','no_workers',CONSTRUCTION))
    store.update_location(item['id'], LAB)
    stats = store.list_locations()['locations'][0]['stats']
    assert stats == {'analyses':3,'compliant':1,'violations':1,'incidents':1,'compliance_rate':50.0}
    assert store.incident_for_report(old)['ppe_config_json'] is None
    assert store.incident_for_report(old)['location'] == 'workshop'
    assert store.incident_for_report(old)['helmet_violation'] == 'yes'


def test_additive_location_migration(store):
    store.analysis_config('old-video')
    with store.connect() as conn:
        conn.execute('DROP TABLE ppe_locations')
        conn.execute('ALTER TABLE ppe_video_policies DROP COLUMN location_name')
    migrated = PPEStore(store.path)
    assert migrated.list_locations()['locations'] == []
    assert migrated.analysis_context('old-video', 'Manual') == ('Manual', DEFAULT)
    with pytest.raises(ValueError):
        migrated.analysis_context('old-video', 'Other')


def test_locations_api_and_mock_inference(store, monkeypatch, tmp_path):
    monkeypatch.setattr(main,'STORE',store)
    monkeypatch.setattr(main,'OLLAMA_BASE_URL','http://mock-ollama')
    monkeypatch.setattr(main,'EVIDENCE_DIR',tmp_path)
    client = TestClient(main.app)
    result = client.post('/api/locations', json={'name':'Lab','config':policy_fields(LAB)})
    assert result.status_code == 201, result.text
    item = result.json()
    assert client.post('/api/locations',json={'name':' lab ','config':policy_fields(LAB)}).status_code == 409
    assert client.post('/api/locations',json={'name':'All locations','config':policy_fields(LAB)}).status_code == 422
    assert client.post('/api/locations',json={'name':'Bad','config':dict(helmet=False,vest=False,boots=False,footwear='enclosed')}).status_code == 422
    assert client.put('/api/locations/unknown',json=policy_fields(LAB)).status_code == 404
    assert client.get('/api/locations').json()['locations'][0]['config'] == LAB
    answer = {'worker_count':1,'workers':[{'position':'center','helmet':'missing','vest':'missing','boots':'worn'}], 'helmet_violation':'yes','vest_violation':'yes','boots_violation':'no'}
    def handler(request):
        payload = json.loads(request.content)
        assert 'helmet: NOT ASSESSED' in payload['messages'][0]['content']
        assert 'Enclosed footwear:' in payload['messages'][0]['content']
        return httpx.Response(200,json={'message':{'content':json.dumps(answer)}})
    real_client = httpx.Client
    monkeypatch.setattr(main.httpx,'Client',lambda **kwargs:real_client(transport=httpx.MockTransport(handler),**kwargs))
    image = BytesIO(); Image.new('RGB',(20,20),'white').save(image,'PNG')
    response = client.post('/api/analyze',data={'location':'lab'},files={'file':('image.png',image.getvalue(),'image/png')})
    assert response.status_code == 200, response.text
    assert response.json()['overall_status'] == 'compliant'
    assert response.json()['location'] == 'Lab'
    assert response.json()['ppe_config'] == LAB
    assert client.put('/api/locations/'+item['id'],json=policy_fields(CONSTRUCTION)).status_code == 200
    assert client.get('/api/locations').json()['locations'][0]['stats']['compliance_rate'] == 100.0
    with store.connect() as conn:
        row = conn.execute('SELECT ppe_config_json FROM analyses').fetchone()
    assert decode(row['ppe_config_json']) == LAB


def test_health_local_and_unconfigured(store, monkeypatch, tmp_path):
    for key in ('AWS_ENDPOINT_URL_S3','AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY','RENDER'):
        monkeypatch.delenv(key,raising=False)
    evidence = EvidenceStore(tmp_path)
    monkeypatch.setattr(main,'STORE',store)
    monkeypatch.setattr(main,'EVIDENCE_STORE',evidence)
    monkeypatch.setattr(main,'EVIDENCE_DIR',tmp_path)
    monkeypatch.setattr(main,'OLLAMA_BASE_URL','')
    checks = TestClient(main.app).get('/api/system-health').json()['checks']
    assert checks['backend']['status'] == checks['database']['status'] == 'online'
    assert checks['storage']['status'] == 'limited'
    assert checks['ollama']['status'] == 'not_configured'


def test_health_ai_status_and_no_inference(monkeypatch):
    real_client = httpx.Client
    def handler(request):
        assert request.method == 'GET' and request.url.path == '/api/tags'
        return httpx.Response(200,json={'models':[{'name':'available'}]})
    monkeypatch.setattr(health.httpx,'Client',lambda **kwargs:real_client(transport=httpx.MockTransport(handler),**kwargs))
    assert health.ollama_check('http://mock',['available'])['status'] == 'online'
    assert health.ollama_check('http://mock',['available','missing'])['status'] == 'limited'


def test_health_storage_probe_and_failure_redaction(store, monkeypatch, tmp_path):
    import boto3
    monkeypatch.setenv('AWS_ENDPOINT_URL_S3','https://mock.invalid')
    monkeypatch.setenv('AWS_ACCESS_KEY_ID','secret-key-id')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY','secret-value')
    evidence = EvidenceStore(tmp_path)
    class MockS3:
        def list_objects_v2(self, **kwargs):
            assert kwargs == {'Bucket':evidence.bucket,'Prefix':'evidence/','MaxKeys':1}
            return {'KeyCount':0}
    monkeypatch.setattr(boto3,'client',lambda *args,**kwargs:MockS3())
    assert health.storage_check(evidence)['status'] == 'online'
    def fail(*args,**kwargs):
        raise RuntimeError('secret-value')
    monkeypatch.setattr(boto3,'client',fail)
    result = health.system_health(store,evidence,'',[])
    assert result['checks']['storage']['status'] == 'unavailable'
    assert 'secret-value' not in json.dumps(result)
