"""Read-only connectivity checks. No inference, incident creation or cloud writes."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
from tempfile import TemporaryFile
from time import monotonic

import httpx


def _check(fn):
    started = monotonic()
    try:
        result = fn()
    except Exception:
        # Do not disclose connection strings, credentials or private server URLs.
        result = {'status': 'unavailable', 'detail': 'Check failed. Verify the service configuration and connectivity.'}
    return {**result, 'latency_ms': round((monotonic() - started) * 1000)}


def database_check(store):
    with store.connect() as conn:
        if store.use_postgres:
            conn.execute("SET LOCAL statement_timeout = '5000ms'")
        conn.execute('SELECT 1 AS ok').fetchone()
    return {'status': 'online', 'detail': 'Read query succeeded.', 'mode': 'PostgreSQL' if store.use_postgres else 'SQLite'}


def storage_check(evidence):
    if not evidence.enabled:
        if evidence.endpoint or (os.getenv('RENDER', '').lower() in ('1', 'true', 'yes')):
            return {'status': 'not_configured', 'mode': 'Local filesystem', 'detail': 'Cloud evidence storage is not fully configured; local files may be temporary.'}
        with TemporaryFile(dir=evidence.folder) as f:
            f.write(b'ppe-health'); f.seek(0)
            if f.read() != b'ppe-health':
                raise OSError('Local storage check failed')
        return {'status': 'limited', 'mode': 'Local filesystem', 'detail': 'Local read/write succeeded; cloud persistence is not configured.'}
    import boto3
    from botocore.config import Config
    client = boto3.client('s3', endpoint_url=evidence.endpoint,
                          region_name=os.getenv('AWS_REGION', 'ap-southeast-1'),
                          config=Config(signature_version='s3v4', s3={'addressing_style': 'path'},
                                        connect_timeout=4, read_timeout=5, retries={'total_max_attempts': 1}))
    client.list_objects_v2(Bucket=evidence.bucket, Prefix='evidence/', MaxKeys=1)
    return {'status': 'online', 'mode': 'Neon Object Storage', 'detail': 'Bucket listing succeeded; upload/download permissions are not tested.'}


def ollama_check(base_url, allowed_models):
    if not base_url:
        return {'status': 'not_configured', 'detail': 'Ollama endpoint has not been configured.', 'available_models': []}
    with httpx.Client(timeout=5, trust_env=False) as client:
        response = client.get(f'{base_url}/api/tags')
        response.raise_for_status()
        models = response.json().get('models')
        if not isinstance(models, list):
            raise ValueError('Unexpected model response')
    known = {item.get('name') or item.get('model') for item in models if isinstance(item, dict)}
    available = [model for model in allowed_models if model in known]
    missing = [model for model in allowed_models if model not in known]
    return {'status': 'limited' if missing or not available else 'online',
            'detail': 'Model listing succeeded; some enabled models are missing or none are available.' if missing or not available else 'Model listing succeeded; inference is not tested.',
            'available_models': available, 'missing_models': missing}


def system_health(store, evidence, base_url, allowed_models):
    # Run independent checks concurrently; do not delay DB status on AI lookup.
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {key: pool.submit(_check, fn) for key, fn in {
            'database': lambda: database_check(store),
            'storage': lambda: storage_check(evidence),
            'ollama': lambda: ollama_check(base_url, allowed_models),
        }.items()}
        checks = {key: job.result() for key, job in jobs.items()}
    return {'checked_at': datetime.now(timezone.utc).isoformat(), 'checks': {
        'backend': {'status': 'online', 'detail': 'Backend responded to this request.'}, **checks}}
