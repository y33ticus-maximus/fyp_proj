"""Prototype PPE image analysis: browser -> FastAPI -> configured Ollama -> browser.

Do not expose this development API on the public internet. It has no authentication.
"""

import base64
from datetime import datetime, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import re
import time
from typing import Literal
from urllib.parse import urlparse
from uuid import uuid4

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
import httpx
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from storage import PPEStore
from ppe_config import PPEConfig, build_prompt, classify
from evidence_store import EvidenceStore
from location_config import LocationCreate
from system_health import system_health
from simulation import MODELS as SIMULATION_MODELS, is_simulation, response as simulation_response
from demo_auth import install_demo_auth
from reporting import available_evidence_ids, recommend_summary_frames, render_summary_pdf

# Load the local .env file without requiring python-dotenv.
# Never commit this file; the remote server URL belongs in your local environment.
BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / '.env'
if ENV_FILE.is_file():
    for line in ENV_FILE.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        os.environ.setdefault(key.strip(), re.sub(r"\s+#.*$", "", value.strip()).strip('"').strip("'"))

OLLAMA_BASE_URL = os.getenv('OLLAMA_BASE_URL', '').rstrip('/')
ALLOWED_MODELS = [name.strip() for name in os.getenv('OLLAMA_MODELS', 'qwen3.8:27b').split(',') if name.strip() and not is_simulation(name.strip())]
REQUEST_TIMEOUT = float(os.getenv('OLLAMA_TIMEOUT_SECONDS', '240'))
MAX_UPLOAD_SIZE = 8 * 1024 * 1024
MAX_IMAGE_SIDE = 1600
EVIDENCE_DIR = BASE_DIR / 'data' / 'evidence'
EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
EVIDENCE_STORE = EvidenceStore(EVIDENCE_DIR)


def evidence_backend():
    """Honor tests that swap EVIDENCE_DIR; production always reuses one store."""
    if EVIDENCE_STORE.folder == EVIDENCE_DIR:
        return EVIDENCE_STORE
    return EvidenceStore(EVIDENCE_DIR)

DB_PATH = Path(os.getenv('PPE_DB_PATH', str(BASE_DIR / 'data' / 'ppe_monitoring.sqlite3')))
INCIDENT_WINDOW_SECONDS = float(os.getenv('PPE_DUPLICATE_WINDOW_SECONDS', '120'))
STORE = PPEStore(DB_PATH, cooldown_seconds=INCIDENT_WINDOW_SECONDS)
OLLAMA_LOCATION = 'local' if urlparse(OLLAMA_BASE_URL).hostname in ('127.0.0.1', 'localhost', '::1') else 'remote'

PPE_PROMPT = """Assess this construction-site image for PPE compliance.
Inspect every VISIBLE WORKER for three PPE types: safety helmets, high-visibility vests,
and apparent protective work boots. Check each visible worker separately.
Use the following image-level violation labels (yes / no / unclear):
- helmet_violation = 'yes' when at least one worker is clearly missing a helmet;
  'no' only when all workers' heads can be assessed and helmets are present;
  otherwise 'unclear'.
- vest_violation = 'yes' when at least one worker clearly lacks a high-visibility vest;
  'no' only when all workers' torsos can be assessed and vests are present;
  otherwise 'unclear'.
- boots_violation = 'yes' when at least one worker clearly has bare feet, sandals,
  open-toed footwear, or clearly lacks boots when the feet are fully visible;
  'no' only if ALL visible workers' feet can be assessed and all appear to wear
  sturdy enclosed work boots; otherwise 'unclear'. Normal closed shoes and
  partially covered feet are ambiguous: do NOT guess.
Appearance cannot prove any boots or shoes meet safety certification standards.
For each worker use 'worn', 'missing', or 'unclear' for helmet, vest, and boots.
Only count people who appear to be working in a PPE-relevant setting.
If no visible workers, set worker_count to 0 and all violation fields to 'unclear'.
Do not invent workers or PPE you cannot see. Never guess when blocked from view.
Return ONLY valid JSON with this exact structure (example is not a prediction):
{
  "worker_count": 2,
  "workers": [{"position": "left", "helmet": "worn", "vest": "missing", "boots": "unclear"}],
  "helmet_violation": "no",
  "vest_violation": "yes",
  "boots_violation": "unclear"
}
For violation fields only use yes/no/unclear. No surrounding commentary or markdown.
"""

PROMPT = """Assess this image for demonstration PPE compliance.

Identify every visible person, regardless of whether they are
in a construction site, classroom, laboratory or indoor environment.
Assess each person separately.

Only assess TWO PPE requirements:
1. Safety helmet
2. Enclosed footwear

HELMET:
- worn: A safety helmet or hard hat is clearly worn.
- missing: No safety helmet is worn, including ordinary caps
  and hats.
- unclear: The head is obstructed or cannot be assessed.

FOOTWEAR:
- worn: Enclosed shoes, sneakers, trainers or boots.
- missing: Slippers, flip-flops, sandals, open-toed footwear
  or bare feet.
- unclear: Feet are obstructed, outside the image or cannot
  be confidently assessed.

Normal enclosed shoes are acceptable for this demonstration.
Do not require certified safety boots.

SAFETY VEST:
- Do not assess safety vests.
- Always set each person's vest field to "worn" as a
  compatibility placeholder.
- Set vest_violation to "no" when people are present.

IMAGE-LEVEL VIOLATION RULES:
- yes: At least one person is clearly missing the required item.
- no: Every visible person is confirmed to be wearing the item.
- unclear: No definite violation is detected, but at least
  one person's PPE cannot be assessed.

Use the existing "boots" field to represent footwear compliance.

If no people are visible, set worker_count to 0, workers to [],
and all three violation fields to "unclear".

Ensure worker_count matches the number of people in workers.
Do not invent people or PPE. Do not guess.

Return ONLY valid JSON using this exact structure:

{
  "worker_count": 1,
  "workers": [
    {
      "position": "center",
      "helmet": "worn",
      "vest": "worn",
      "boots": "missing"
    }
  ],
  "helmet_violation": "no",
  "vest_violation": "no",
  "boots_violation": "yes"
}

The JSON above is an example, not a prediction.
Use only worn/missing/unclear for individual PPE fields.
Use only yes/no/unclear for violation fields.
Do not include markdown or additional commentary.
"""


TriState = Literal['yes', 'no', 'unclear']
WorkerPPE = Literal['worn', 'missing', 'unclear']


class Worker(BaseModel):
    model_config = ConfigDict(extra='ignore')
    position: str = ''
    helmet: WorkerPPE = 'unclear'
    vest: WorkerPPE = 'unclear'
    boots: WorkerPPE = 'unclear'

    @field_validator('helmet', 'vest', 'boots', mode='before')
    @classmethod
    def normalise_worker_ppe(cls, value):
        return value.strip().lower() if isinstance(value, str) else value


class PPEOutput(BaseModel):
    model_config = ConfigDict(extra='ignore')
    worker_count: int
    workers: list[Worker] = Field(default_factory=list)
    helmet_violation: TriState
    vest_violation: TriState
    boots_violation: TriState = 'unclear'


def extract_response(content: str) -> PPEOutput:
    if not content or not content.strip():
        raise ValueError('Model returned an empty response.')
    cleaned = re.sub(r'^\s*```(?:json)?\s*|\s*```\s*$', '', content.strip(), flags=re.IGNORECASE)
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find('{'), cleaned.rfind('}')
        if start == -1 or end < start:
            raise ValueError('Model response is not valid JSON.') from None
        try:
            payload = json.loads(cleaned[start:end + 1])
        except json.JSONDecodeError:
            raise ValueError('Model response contains malformed JSON.') from None
    try:
        parsed = PPEOutput.model_validate(payload)
    except ValidationError:
        raise ValueError('Model JSON is missing or has invalid PPE classification fields.') from None
    if parsed.worker_count < 0 or parsed.worker_count > 100:
        raise ValueError('Model returned an invalid worker count.')
    return parsed


def overall_status(output: PPEOutput, review_unclear_boots: bool = False) -> str:
    """Boot uncertainty is visible but does not flood incident alerts by default.

    When a site explicitly chooses to review uncertain footwear, it can opt in.
    No result marked boots_unverified should be counted as fully PPE compliant.
    """
    if output.worker_count == 0:
        return 'no_workers'
    if 'yes' in (output.helmet_violation, output.vest_violation, output.boots_violation):
        return 'violation'
    if 'unclear' in (output.helmet_violation, output.vest_violation):
        return 'unclear'
    if output.boots_violation == 'unclear':
        return 'unclear' if review_unclear_boots else 'boots_unverified'
    return 'compliant'


def consistency_warnings(output: PPEOutput) -> list[str]:
    """Identify contradictory VLM fields before a result can be called compliant.

    The checks are deliberately conservative: an inconsistent response needs
    human review, not an automatically invented PPE violation.
    """
    warnings = []
    listed_workers = len(output.workers)
    if listed_workers != output.worker_count:
        warnings.append(
            f'Model reported {output.worker_count} worker(s) but gave '
            f'{listed_workers} individual worker assessment(s).'
        )

    for item, label in (('helmet', 'Helmet'), ('vest', 'Safety vest'), ('boots', 'Boots')):
        values = [getattr(worker, item) for worker in output.workers]
        image_flag = getattr(output, f'{item}_violation')
        if image_flag == 'no' and ('missing' in values or 'unclear' in values):
            warnings.append(
                f'{label}: image-level result says no violation, but at least '
                'one worker is marked missing or unclear.'
            )
        elif image_flag == 'yes' and listed_workers == output.worker_count \
                and 'missing' not in values:
            warnings.append(
                f'{label}: image-level result reports a violation, but no '
                'individual worker is marked missing.'
            )

    if output.worker_count == 0 and any(
        getattr(output, f'{item}_violation') != 'unclear'
        for item in ('helmet', 'vest', 'boots')
    ):
        warnings.append(
            'No workers were detected, but image-level PPE fields are not all unclear.'
        )
    return warnings


def validated_overall_status(output: PPEOutput,
                             review_unclear_boots: bool = False) -> tuple[str, list[str]]:
    warnings = consistency_warnings(output)
    status = overall_status(output, review_unclear_boots=review_unclear_boots)
    if warnings and status in ('compliant', 'boots_unverified', 'no_workers'):
        if status == 'no_workers' and not output.workers:
            # A no-worker image should not create an alert solely because the
            # model filled in an inconsistent image-level PPE field.
            return status, warnings
        # Preserve the opt-in footwear review policy. Contradictory boots-only
        # responses are not compliant, but should not create alerts by default.
        boots_only = (not review_unclear_boots
                      and output.helmet_violation == 'no'
                      and output.vest_violation == 'no'
                      and all(warning.startswith('Boots:') for warning in warnings))
        status = 'boots_unverified' if boots_only else 'unclear'
    return status, warnings


def normalise_image(contents: bytes) -> bytes:
    """Check that bytes are an actual image; normalise dimensions/orientation to JPEG."""
    try:
        with Image.open(BytesIO(contents)) as raw:
            if raw.format not in ('JPEG', 'PNG', 'WEBP'):
                raise ValueError('Only JPEG, PNG and WebP images are supported.')
            if raw.width * raw.height > 30_000_000:
                raise ValueError('Image resolution is too large.')
            image = ImageOps.exif_transpose(raw).convert('RGB')
            image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
            result = BytesIO()
            image.save(result, format='JPEG', quality=88, optimize=True)
            return result.getvalue()
    except (UnidentifiedImageError, OSError):
        raise ValueError('This file is not a readable image.') from None


from contextlib import asynccontextmanager

@asynccontextmanager
async def telegram_lifespan(app: FastAPI):
    TELEGRAM_NOTIFIER.start()
    try:
        yield
    finally:
        TELEGRAM_NOTIFIER.stop()

app = FastAPI(title='PPE Safety Manager', version='0.2.0', lifespan=telegram_lifespan)
install_demo_auth(app)

# Optional Telegram alerts for newly created PPE violation incidents.
# Delivery runs in a background thread and does not delay Qwen inference.
from telegram_notifier import TelegramIncidentNotifier

TELEGRAM_NOTIFIER = TelegramIncidentNotifier(DB_PATH, EVIDENCE_DIR)




@app.get('/api/health')
def health():
    return {'status': 'ready', 'ollama_configured': bool(OLLAMA_BASE_URL), 'models': ALLOWED_MODELS, 'database': 'ready', 'database_engine': 'postgres' if STORE.use_postgres else 'sqlite', 'evidence_storage': 'neon' if EVIDENCE_STORE.enabled else 'local'}


@app.get('/api/system-health')
def service_health():
    return system_health(STORE, evidence_backend(), OLLAMA_BASE_URL, ALLOWED_MODELS)


@app.get('/api/locations')
def list_locations():
    return STORE.list_locations()


@app.post('/api/locations', status_code=201)
def add_location(location: LocationCreate):
    try:
        return STORE.create_location(location.name, location.config.snapshot())
    except ValueError as error:
        raise HTTPException(409, detail=str(error)) from None


@app.put('/api/locations/{location_id}')
def edit_location(location_id: str, config: PPEConfig):
    result = STORE.update_location(location_id, config.snapshot())
    if result is None:
        raise HTTPException(404, detail='Location not found.')
    return result


@app.get('/api/models')
def available_models():
    """Check which allowed model names are currently present on Ollama."""
    if not OLLAMA_BASE_URL:
        return {'connected': False, 'models': ALLOWED_MODELS, 'simulation_models': SIMULATION_MODELS, 'available': [], 'error': 'OLLAMA_BASE_URL is not set in backend/.env.'}
    try:
        with httpx.Client(timeout=8, trust_env=False) as client:
            response = client.get(f'{OLLAMA_BASE_URL}/api/tags')
            response.raise_for_status()
            remote = response.json()
        known = {item.get('name', '') for item in remote.get('models', []) if isinstance(item, dict)}
        return {'connected': True, 'models': ALLOWED_MODELS, 'simulation_models': SIMULATION_MODELS, 'available': [m for m in ALLOWED_MODELS if m in known], 'deployment': OLLAMA_LOCATION}
    except (httpx.HTTPError, ValueError, KeyError):
        return {'connected': False, 'models': ALLOWED_MODELS, 'simulation_models': SIMULATION_MODELS, 'available': [], 'error': 'Cannot reach the configured Ollama server. Check its address and your network access.'}


@app.get('/api/ppe-config')
def get_ppe_config():
    return STORE.get_ppe_config()


@app.put('/api/ppe-config')
def save_ppe_config(config: PPEConfig):
    return STORE.set_ppe_config(config.snapshot())


@app.post('/api/analyze')
def analyze(file: UploadFile = File(...), model: str = Form(ALLOWED_MODELS[0] if ALLOWED_MODELS else 'qwen3.8:27b'),
            location: str = Form('Manual upload'), camera: str = Form('UPLOAD'),
            review_unclear_boots: bool = Form(False), video_session_id: str = Form(''),
            video_name: str = Form(''), video_timestamp_seconds: float | None = Form(None)):
    simulated = model in SIMULATION_MODELS
    if is_simulation(model) and not simulated:
        raise HTTPException(400, detail='Unknown simulation scenario.')
    if not simulated and not OLLAMA_BASE_URL:
        raise HTTPException(503, detail='Ollama is not configured. Set OLLAMA_BASE_URL in backend/.env.')
    if not simulated and model not in ALLOWED_MODELS:
        raise HTTPException(400, detail='That model is not enabled in backend/.env.')
    if file.content_type not in ('image/jpeg', 'image/png', 'image/webp'):
        raise HTTPException(415, detail='Upload a JPG, PNG or WebP image.')
    contents = file.file.read(MAX_UPLOAD_SIZE + 1)
    if len(contents) > MAX_UPLOAD_SIZE:
        raise HTTPException(413, detail='Image too large. Maximum upload size is 8 MB.')
    if not contents:
        raise HTTPException(400, detail='Image is empty.')
    try:
        image_bytes = normalise_image(contents)
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from None

    location = location.strip()[:100] or 'Manual upload'
    camera = camera.strip()[:50] or 'UPLOAD'
    if video_timestamp_seconds is not None and (not 0 <= video_timestamp_seconds <= 86_400 * 7):
        raise HTTPException(400, detail='Invalid video frame timestamp.')
    video_session_id = (video_session_id or '')[:128]
    if video_session_id.startswith('simulation:'):
        raise HTTPException(400, detail='Reserved video session identifier.')
    if simulated and video_session_id:
        # Separate namespaces for real videos and each synthetic scenario.
        import hashlib
        video_session_id = 'simulation:' + hashlib.sha256((model + ':' + video_session_id).encode()).hexdigest()
    video_name = (video_name or '')[:255]
    try:
        location, config = STORE.analysis_context(video_session_id, location)
    except ValueError as error:
        raise HTTPException(409, detail=str(error)) from None
    started = time.monotonic()

    def record_failure(message: str):
        STORE.save_failure(
            model=model, location=location, camera=camera, message=message,
            processing_seconds=round(time.monotonic() - started, 2),
            video_session_id=video_session_id, video_name=video_name,
            video_seconds=video_timestamp_seconds, ppe_config=config,
        )

    try:
        if simulated:
            parsed = extract_response(simulation_response(model, STORE.video_frame_count(video_session_id)))
        else:
            request_json = {
                'model': model,
                'messages': [{'role': 'user', 'content': build_prompt(config), 'images': [base64.b64encode(image_bytes).decode('ascii')]}],
                'stream': False,
                'format': 'json',
                'options': {'temperature': 0},
            }
            with httpx.Client(timeout=REQUEST_TIMEOUT, trust_env=False) as client:
                response = client.post(f'{OLLAMA_BASE_URL}/api/chat', json=request_json)
                response.raise_for_status()
                body = response.json()
            content = body.get('message', {}).get('content', '')
            parsed = extract_response(content)
    except httpx.TimeoutException:
        message = f'The configured model did not respond within {REQUEST_TIMEOUT:g} seconds.'
        record_failure(message)
        raise HTTPException(504, detail=message) from None
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        if status == 404:
            detail = f'Model {model} is not available on Ollama.'
        else:
            detail = f'Ollama returned HTTP {status}. Check the backend terminal for details.'
        record_failure(detail)
        raise HTTPException(502, detail=detail) from None
    except (httpx.RequestError, httpx.InvalidURL):
        message = 'Cannot connect to the configured Ollama server. Verify your network and backend/.env.'
        record_failure(message)
        raise HTTPException(502, detail=message) from None
    except (ValueError, KeyError, TypeError) as error:
        message = f'Model response could not be used: {error}'
        record_failure(message)
        raise HTTPException(502, detail=message) from None

    duration = round(time.monotonic() - started, 2)
    overall, warnings, fields, workers = classify(
        parsed, config, validated_overall_status, review_unclear_boots
    )
    evidence_url = None
    # Evidence images have no base64 representation in browser localStorage.
    if simulated or overall in ('violation', 'unclear') or video_name:
        filename = f'{uuid4().hex}.jpg'
        evidence_url = evidence_backend().save(filename, image_bytes)

    result = {
        'model': model,
        'simulated': simulated,
        'overall_status': overall,
        **fields,
        'ppe_config': config,
        'review_unclear_boots': review_unclear_boots,
        'worker_count': parsed.worker_count,
        'workers': workers,
        'validation_warnings': warnings,
        'processing_seconds': duration,
        'analyzed_at': datetime.now(timezone.utc).isoformat(),
        'evidence_url': evidence_url,
        'location': location,
        'camera': camera,
    }
    record = STORE.save_analysis(result, video_session_id=video_session_id,
                                 video_name=video_name, video_seconds=video_timestamp_seconds)
    return {**result, **record}


@app.get('/api/evidence/{filename}')
def evidence(filename: str):
    if not re.fullmatch(r'[a-f0-9]{32}\.jpg', filename):
        raise HTTPException(404, detail='Evidence image not found.')
    path = evidence_backend().ensure_local(filename)
    if path is None:
        raise HTTPException(404, detail='Evidence image not found.')
    return FileResponse(path, media_type='image/jpeg', headers={'Cache-Control': 'private, max-age=3600', 'X-Content-Type-Options': 'nosniff'})


# Persistent state is accessible even when the Ollama model is disconnected.
class SimulationCleanupRequest(BaseModel):
    confirmation: Literal['CLEAR SIMULATION DATA']


@app.post('/api/simulation/clear')
def clear_simulation_data(payload: SimulationCleanupRequest):
    try:
        counts, urls = STORE.clear_simulation_records()
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from None
    # Database transaction has committed. Delete only valid UUID files that were
    # exclusively referenced by removed records. Never enumerate/delete a bucket.
    evidence = evidence_backend()
    removed = failed = skipped = 0
    for url in urls:
        name = evidence.name_from_url(url)
        if not name:
            skipped += 1
            continue
        try:
            evidence.delete(name)
            removed += 1
        except Exception:
            failed += 1
    return {'deleted': counts, 'evidence_removed': removed,
            'evidence_failed': failed, 'evidence_skipped': skipped}


@app.get('/api/state')
def dashboard_state(source: Literal['real', 'simulation', 'all'] = 'real'):
    return STORE.state(source=source)


@app.get('/api/analytics')
def monitoring_analytics(period: Literal['7', '30', 'all'] = '7',
                         location: str = Query(default='All locations', max_length=100),
                         policy: Literal['all', 'legacy', 'construction', 'demo', 'laboratory', 'custom'] = 'all',
                         source: Literal['real', 'simulation', 'all'] = 'real'):
    """Aggregate SQLite analysis attempts for monitoring, never model accuracy."""
    return STORE.analytics(period=period, location=location, policy=policy, source=source)


class IncidentStatusChange(BaseModel):
    status: Literal['Open', 'Review', 'Resolved', 'Dismissed']


@app.patch('/api/incidents/{incident_id}')
def change_incident(incident_id: int, update: IncidentStatusChange):
    if not STORE.update_status(incident_id, update.status):
        raise HTTPException(404, detail='Incident not found.')
    return {'ok': True}


@app.delete('/api/incidents/{incident_id}/notification')
def delete_incident_notification(incident_id: int):
    if not STORE.delete_incident_notification(incident_id):
        raise HTTPException(404, detail='Notification not found.')
    return {'ok': True}


# PPE_ARCHIVE_HISTORY_V1
@app.post('/api/incidents/{incident_id}/archive')
def archive_incident(incident_id: int):
    if not STORE.archive_incident(incident_id):
        raise HTTPException(
            404, detail='Active incident not found.'
        )
    return {'ok': True}


@app.get('/api/incidents/{incident_id}/analyses')
def incident_frames(incident_id: int):
    return {'analyses': STORE.incident_analyses(incident_id)}


class SummaryReportRequest(BaseModel):
    analysis_ids: list[int] = Field(default_factory=list, max_length=6)


@app.get('/api/incidents/{incident_id}/report-options')
def incident_report_options(incident_id: int):
    if STORE.incident_for_report(incident_id) is None:
        raise HTTPException(404, detail='Incident not found.')
    analyses = STORE.incident_analyses(incident_id)
    available = available_evidence_ids(analyses, EVIDENCE_DIR)
    recommended = recommend_summary_frames(analyses, EVIDENCE_DIR)
    return {'availableIds': available, 'recommendedIds': recommended, 'maxFrames': 6}


@app.post('/api/incidents/{incident_id}/summary-report')
def download_summary_report(incident_id: int, selection: SummaryReportRequest):
    incident = STORE.incident_for_report(incident_id)
    if incident is None:
        raise HTTPException(404, detail='Incident not found.')
    analyses = STORE.incident_analyses(incident_id)
    available_ids = {row['id'] for row in analyses}
    selected_ids = selection.analysis_ids
    if len(selected_ids) != len(set(selected_ids)) or any(
        analysis_id not in available_ids for analysis_id in selected_ids
    ):
        raise HTTPException(400, detail='Selected frames must belong to this incident and be unique.')
    if any(analysis_id not in available_evidence_ids(analyses, EVIDENCE_DIR)
           for analysis_id in selected_ids):
        raise HTTPException(400, detail='One or more selected evidence files are unavailable. Refresh the report preview.')
    review = STORE.review_history(incident_id)
    try:
        pdf = render_summary_pdf(incident, analyses, review, selected_ids, EVIDENCE_DIR)
    except ImportError:
        raise HTTPException(503, detail='PDF export requires ReportLab. Install backend requirements.') from None
    return Response(
        content=pdf, media_type='application/pdf',
        headers={
            'Content-Disposition': f'attachment; filename="PPE_Incident_{incident_id}_Summary.pdf"',
            'Cache-Control': 'no-store',
            'X-Content-Type-Options': 'nosniff',
        },
    )


class HumanReviewSubmission(BaseModel):
    finding: Literal['confirmed', 'false_alert', 'inconclusive']
    reviewer: str = Field(min_length=1, max_length=80)
    notes: str = Field(min_length=8, max_length=1000)


class HumanReviewAction(BaseModel):
    action: Literal['start', 'resolve', 'dismiss', 'reopen']
    reviewer: str = Field(min_length=1, max_length=80)
    notes: str = Field(default='', max_length=1000)


@app.get('/api/incidents/{incident_id}/reviews')
def incident_reviews(incident_id: int):
    review = STORE.review_history(incident_id)
    if review is None:
        raise HTTPException(404, detail='Incident not found.')
    return review


@app.post('/api/incidents/{incident_id}/reviews')
def save_incident_review(incident_id: int, update: HumanReviewSubmission):
    try:
        review = STORE.record_review(incident_id, finding=update.finding,
                                     reviewer=update.reviewer, notes=update.notes)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    if review is None:
        raise HTTPException(404, detail='Incident not found.')
    return review


@app.post('/api/incidents/{incident_id}/review-actions')
def change_review_status(incident_id: int, update: HumanReviewAction):
    try:
        review = STORE.review_action(incident_id, action=update.action,
                                     reviewer=update.reviewer, notes=update.notes)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    if review is None:
        raise HTTPException(404, detail='Incident not found.')
    return review


class NotificationChange(BaseModel):
    read: bool = True


@app.patch('/api/notifications/{notification_id}')
def change_notification(notification_id: str, update: NotificationChange):
    match = re.fullmatch(r'notification-(\d+)', notification_id)
    if not match or not STORE.mark_notification(int(match.group(1)), update.read):
        raise HTTPException(404, detail='Notification not found.')
    return {'ok': True}


@app.post('/api/notifications/mark-all-read')
def read_all_notifications(source: Literal['real', 'simulation', 'all'] = 'real'):
    STORE.mark_all_read(source)
    return {'ok': True}


class BrowserMigration(BaseModel):
    client_id: str = Field(min_length=1, max_length=128)
    items: list[dict] = Field(default_factory=list)
    notifications: list[dict] = Field(default_factory=list)


@app.post('/api/migrate-browser-state')
def migrate_browser_state(payload: BrowserMigration):
    if len(payload.items) > 5000 or len(payload.notifications) > 5000:
        raise HTTPException(413, detail='Too many legacy incidents to import in one request.')
    count = STORE.import_browser_incidents(payload.client_id, payload.items, payload.notifications)
    return {'imported': count}

# PPE_LIVE_SESSION_API_STAGE2A
from live_sessions import install_live_session_routes

install_live_session_routes(app, STORE, ALLOWED_MODELS)

# PPE_LIVE_FRAME_API_STAGE2B
from live_frames import install_live_frame_routes

install_live_frame_routes(
    app, STORE, ALLOWED_MODELS, OLLAMA_BASE_URL,
    REQUEST_TIMEOUT, PROMPT, normalise_image,
    extract_response, validated_overall_status,
    EVIDENCE_DIR, evidence_store=EVIDENCE_STORE,
)

# Read-only Live Monitoring Session PDF export.
from session_reporting import install_session_report_routes
install_session_report_routes(app, STORE, EVIDENCE_DIR)

# Read-only delivery diagnostics (localhost only).
from telegram_notifier import install_telegram_status_routes
install_telegram_status_routes(app, TELEGRAM_NOTIFIER)
