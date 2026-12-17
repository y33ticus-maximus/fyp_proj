"""SQLite storage for PPE analyses, incidents and in-app notifications.

No model connection is required for this module. All database writes are transactional.
This is a single-user/small-prototype store, not a multi-tenant production service.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from uuid import uuid4
from location_config import location_key
from live_schema import migrate_live_schema
from pg_compat import postgres_enabled, postgres_connection
from ppe_config import DEFAULT, decode, encode, footwear_label
from simulation import is_simulation, sql_scope

SGT = timezone(timedelta(hours=8))
ALERT_STATES = {'violation', 'unclear'}
INCIDENT_STATUSES = {'Open', 'Review', 'Resolved', 'Dismissed', 'Archived'}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def issue_for_result(result: dict) -> tuple[str, str, str, str]:
    tokens, descriptions = [], []
    for key, token, description in (
        ('helmet_violation', 'helmet', 'Missing hard hat'),
        ('vest_violation', 'vest', 'Missing safety vest'),
        ('boots_violation', 'boots', 'Unsuitable enclosed footwear' if footwear_label(result.get('ppe_config')) == 'Enclosed footwear' else 'Missing protective boots (visual)'),
    ):
        if result.get(key) == 'yes':
            tokens.append(token)
            descriptions.append(description)
    if not tokens:
        # The unclear incident must have a meaningful grouping key.
        unclear_parts = [key for key in ('helmet', 'vest', 'boots')
                         if result.get(f'{key}_violation') == 'unclear']
        tokens = ['review', *unclear_parts]
        descriptions = ['PPE assessment unclear']
    status = 'Review' if result['overall_status'] == 'unclear' else 'Open'
    severity = 'High' if result.get('helmet_violation') == 'yes' else 'Medium'
    return '+'.join(tokens), ' + '.join(descriptions), status, severity


class PPEStore:
    def __init__(self, path: Path, cooldown_seconds: float = 120):
        self.path = Path(path)
        self.use_postgres = postgres_enabled()
        if not self.use_postgres:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.cooldown_seconds = max(0.0, cooldown_seconds)
        self.initialize()
        if not self.use_postgres:
            migrate_live_schema(self.path)
        self.migrate_ppe_config()

    @contextmanager
    def connect(self):
        if self.use_postgres:
            with postgres_connection() as conn:
                yield conn
            return
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys = ON')
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self):
        if self.use_postgres:
            schema = (Path(__file__).resolve().parent / "postgres_schema.sql").read_text(encoding="utf-8")
            with self.connect() as conn:
                # The schema deliberately contains no procedural SQL, so statements
                # can be run one-by-one through the psycopg extended query protocol.
                for statement in schema.split(";"):
                    if statement.strip():
                        conn.execute(statement)
            return
        with self.connect() as conn:
            conn.execute('PRAGMA journal_mode = WAL')
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS incidents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    issue_key TEXT NOT NULL,
                    issue TEXT NOT NULL,
                    status TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    location TEXT NOT NULL,
                    camera TEXT NOT NULL,
                    source TEXT NOT NULL,
                    model TEXT,
                    worker_count INTEGER,
                    helmet_violation TEXT,
                    vest_violation TEXT,
                    boots_violation TEXT,
                    processing_seconds REAL,
                    evidence_url TEXT,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    detection_count INTEGER NOT NULL DEFAULT 1,
                    video_session_id TEXT,
                    video_name TEXT,
                    first_video_seconds REAL,
                    last_video_seconds REAL,
                    legacy_key TEXT UNIQUE
                );
                CREATE INDEX IF NOT EXISTS ix_incidents_video
                  ON incidents(video_session_id, issue_key, last_video_seconds);
                CREATE TABLE IF NOT EXISTS analyses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    analyzed_at TEXT NOT NULL,
                    model TEXT NOT NULL,
                    overall_status TEXT NOT NULL,
                    helmet_violation TEXT,
                    vest_violation TEXT,
                    boots_violation TEXT,
                    worker_count INTEGER NOT NULL DEFAULT 0,
                    processing_seconds REAL,
                    location TEXT NOT NULL,
                    camera TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    video_session_id TEXT,
                    video_name TEXT,
                    video_seconds REAL,
                    evidence_url TEXT,
                    review_unclear_boots INTEGER NOT NULL DEFAULT 0,
                    incident_id INTEGER REFERENCES incidents(id),
                    error_text TEXT,
                    result_json TEXT
                );
                CREATE INDEX IF NOT EXISTS ix_analyses_incident ON analyses(incident_id);
                CREATE INDEX IF NOT EXISTS ix_analyses_status_time ON analyses(overall_status, analyzed_at);
                CREATE INDEX IF NOT EXISTS ix_analyses_time_location ON analyses(analyzed_at, location);
                CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    incident_id INTEGER NOT NULL UNIQUE REFERENCES incidents(id),
                    is_read INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS incident_reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    incident_id INTEGER NOT NULL REFERENCES incidents(id),
                    action TEXT NOT NULL,
                    finding TEXT,
                    reviewer TEXT NOT NULL,
                    notes TEXT NOT NULL,
                    from_status TEXT NOT NULL,
                    to_status TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_incident_reviews_incident
                    ON incident_reviews(incident_id, id);
            ''')

    def migrate_ppe_config(self):
        """Add nullable snapshots only. Never backfill or change legacy results."""
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('CREATE TABLE IF NOT EXISTS ppe_settings (id INTEGER PRIMARY KEY, config_json TEXT NOT NULL)')
            conn.execute('CREATE TABLE IF NOT EXISTS ppe_video_policies (video_session_id TEXT PRIMARY KEY, config_json TEXT NOT NULL)')
            conn.execute('CREATE TABLE IF NOT EXISTS ppe_locations (id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE, config_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)')
            if self.use_postgres:
                conn.execute('ALTER TABLE ppe_video_policies ADD COLUMN IF NOT EXISTS location_name TEXT')
            elif 'location_name' not in {row['name'] for row in conn.execute('PRAGMA table_info(ppe_video_policies)')}:
                conn.execute('ALTER TABLE ppe_video_policies ADD COLUMN location_name TEXT')
            for table in ('incidents', 'analyses', 'monitoring_sessions'):
                if self.use_postgres:
                    conn.execute(f'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS ppe_config_json TEXT')
                else:
                    columns = {row['name'] for row in conn.execute(f'PRAGMA table_info({table})')}
                    if 'ppe_config_json' not in columns:
                        conn.execute(f'ALTER TABLE {table} ADD COLUMN ppe_config_json TEXT')

    def clear_simulation_records(self):
        """Remove only explicitly marked test rows; never reset IDs or global settings."""
        sim = sql_scope('simulation')
        real = sql_scope('real')
        incident_ids = f'SELECT id FROM incidents WHERE {sim}'
        session_ids = f'SELECT id FROM monitoring_sessions WHERE {sim}'
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            # A hidden browser tab can interrupt monitoring without ending it.
            # Only explicitly stopped simulation sessions are safe to remove.
            if conn.execute(f"SELECT id FROM monitoring_sessions WHERE {sim} AND COALESCE(status, '') <> 'stopped' LIMIT 1").fetchone():
                raise ValueError('Stop all running or interrupted simulated live sessions before clearing simulation data.')
            # Refuse inconsistent mixed-source relationships instead of modifying real records.
            for table, key, target in (('analyses', 'incident_id', incident_ids),
                                       ('analyses', 'monitoring_session_id', session_ids),
                                       ('incidents', 'monitoring_session_id', session_ids)):
                if conn.execute(f'SELECT id FROM {table} WHERE {real} AND {key} IN ({target}) LIMIT 1').fetchone():
                    raise ValueError('Mixed real/simulated records found. Cleanup cancelled to protect real data.')
            if conn.execute(f'SELECT id FROM analyses WHERE {sim} AND incident_id IN (SELECT id FROM incidents WHERE {real}) LIMIT 1').fetchone():
                raise ValueError('Mixed real/simulated incident found. Cleanup cancelled.')
            if conn.execute(f'SELECT id FROM session_events WHERE incident_id IN ({incident_ids}) AND monitoring_session_id NOT IN ({session_ids}) LIMIT 1').fetchone():
                raise ValueError('Mixed real/simulated session events found. Cleanup cancelled.')
            # Capture exact evidence URLs before removing rows. Shared files are excluded.
            urls = {row['evidence_url'] for table in ('analyses', 'incidents')
                    for row in conn.execute(f'SELECT evidence_url FROM {table} WHERE {sim} AND evidence_url IS NOT NULL').fetchall()}
            counts = {}
            for table in ('notifications', 'incident_reviews'):
                counts[table] = conn.execute(f'DELETE FROM {table} WHERE incident_id IN ({incident_ids})').rowcount
            if self.use_postgres or conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='telegram_alert_outbox'").fetchone():
                counts['telegram_alert_outbox'] = conn.execute(f'DELETE FROM telegram_alert_outbox WHERE incident_id IN ({incident_ids})').rowcount
            counts['session_events'] = conn.execute(f'DELETE FROM session_events WHERE monitoring_session_id IN ({session_ids})').rowcount
            for table in ('analyses', 'incidents', 'monitoring_sessions'):
                counts[table] = conn.execute(f'DELETE FROM {table} WHERE {sim}').rowcount
            counts['video_policies'] = conn.execute("DELETE FROM ppe_video_policies WHERE substr(video_session_id, 1, 11) = 'simulation:' AND video_session_id NOT IN (SELECT video_session_id FROM analyses WHERE video_session_id IS NOT NULL) AND video_session_id NOT IN (SELECT video_session_id FROM incidents WHERE video_session_id IS NOT NULL)").rowcount
            exclusive = []
            for url in sorted(urls):
                if not any(conn.execute(f'SELECT id FROM {table} WHERE evidence_url=? LIMIT 1', (url,)).fetchone() for table in ('analyses', 'incidents')):
                    exclusive.append(url)
        return counts, exclusive

    def get_ppe_config(self, conn=None):
        if conn is None:
            with self.connect() as connection:
                return self.get_ppe_config(connection)
        row = conn.execute('SELECT config_json FROM ppe_settings WHERE id=1').fetchone()
        return decode(row['config_json']) if row else dict(DEFAULT)

    def set_ppe_config(self, config):
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('INSERT INTO ppe_settings (id, config_json) VALUES (1, ?) ON CONFLICT (id) DO UPDATE SET config_json=excluded.config_json', (encode(config),))
        return config

    @staticmethod
    def _location_record(row):
        return {'id': row['id'], 'name': row['name'], 'config': decode(row['config_json']),
                'created_at': row['created_at'], 'updated_at': row['updated_at']}

    def list_locations(self):
        with self.connect() as conn:
            rows = conn.execute('SELECT * FROM ppe_locations ORDER BY name_key').fetchall()
            counts = conn.execute("""SELECT location, COUNT(*) AS total,
                SUM(CASE WHEN overall_status='compliant' THEN 1 ELSE 0 END) AS compliant,
                SUM(CASE WHEN overall_status='violation' THEN 1 ELSE 0 END) AS violations
                FROM analyses WHERE substr(COALESCE(model, ''), 1, 11) <> 'SIMULATION:' GROUP BY location""").fetchall()
            incidents = conn.execute("SELECT location, COUNT(*) AS total FROM incidents WHERE substr(COALESCE(model, ''), 1, 11) <> 'SIMULATION:' GROUP BY location").fetchall()
            default = self.get_ppe_config(conn)
        stats = {}
        for row in counts:
            group = stats.setdefault(location_key(row['location']), {'analyses': 0, 'compliant': 0, 'violations': 0, 'incidents': 0})
            for key, column in [('analyses', 'total'), ('compliant', 'compliant'), ('violations', 'violations')]:
                group[key] += int(row[column] or 0)
        for row in incidents:
            stats.setdefault(location_key(row['location']), {'analyses': 0, 'compliant': 0, 'violations': 0, 'incidents': 0})['incidents'] += int(row['total'])
        items = []
        for row in rows:
            item = self._location_record(row)
            group = stats.get(row['name_key'], {'analyses': 0, 'compliant': 0, 'violations': 0, 'incidents': 0})
            decisive = group['compliant'] + group['violations']
            item['stats'] = {**group, 'compliance_rate': round(100 * group['compliant'] / decisive, 1) if decisive else None}
            items.append(item)
        return {'locations': items, 'default_config': default}

    def create_location(self, name, config):
        now = utc_now()
        identity = uuid4().hex
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if conn.execute('SELECT id FROM ppe_locations WHERE name_key=?', (location_key(name),)).fetchone():
                raise ValueError('A location with that name already exists.')
            conn.execute('INSERT INTO ppe_locations (id, name, name_key, config_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)',
                         (identity, name, location_key(name), encode(config), now, now))
            return self._location_record(conn.execute('SELECT * FROM ppe_locations WHERE id=?', (identity,)).fetchone())

    def update_location(self, identity, config):
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if not conn.execute('SELECT id FROM ppe_locations WHERE id=?', (identity,)).fetchone():
                return None
            conn.execute('UPDATE ppe_locations SET config_json=?, updated_at=? WHERE id=?', (encode(config), utc_now(), identity))
            return self._location_record(conn.execute('SELECT * FROM ppe_locations WHERE id=?', (identity,)).fetchone())

    def resolve_location(self, location, conn=None):
        if conn is None:
            with self.connect() as connection:
                return self.resolve_location(location, connection)
        if location is not None:
            row = conn.execute('SELECT * FROM ppe_locations WHERE name_key=?', (location_key(location),)).fetchone()
            if row:
                return row['name'], decode(row['config_json'])
        return location, self.get_ppe_config(conn)

    def analysis_context(self, video_session_id='', location=None):
        if not video_session_id:
            return self.resolve_location(location)
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            name, config = self.resolve_location(location, conn)
            row = conn.execute('SELECT config_json, location_name FROM ppe_video_policies WHERE video_session_id=?', (video_session_id,)).fetchone()
            if row:
                locked = row['location_name']
                if locked is None and location is not None:
                    previous = conn.execute('SELECT location FROM analyses WHERE video_session_id=? ORDER BY id LIMIT 1', (video_session_id,)).fetchone()
                    locked = previous['location'] if previous else name
                    if location_key(locked) != location_key(name):
                        raise ValueError('This video is locked to another location. Start a new video analysis.')
                    conn.execute('UPDATE ppe_video_policies SET location_name=? WHERE video_session_id=?', (locked, video_session_id))
                if locked is not None and name is not None and location_key(locked) != location_key(name):
                    raise ValueError('This video is locked to another location. Start a new video analysis.')
                return locked if locked is not None else name, decode(row['config_json'])
            if conn.execute('SELECT id FROM analyses WHERE video_session_id=? LIMIT 1', (video_session_id,)).fetchone():
                raise ValueError('This video began before PPE configuration was recorded. Start a new video analysis.')
            conn.execute('INSERT INTO ppe_video_policies (video_session_id, config_json, location_name) VALUES (?, ?, ?)', (video_session_id, encode(config), name))
            return name, config

    def analysis_config(self, video_session_id='', location=None):
        return self.analysis_context(video_session_id, location)[1]

    def video_frame_count(self, session_id):
        if not session_id:
            return 0
        with self.connect() as conn:
            return conn.execute('SELECT COUNT(*) FROM analyses WHERE video_session_id=?', (session_id,)).fetchone()[0]

    def save_analysis(self, result: dict, *, video_session_id: str = '',
                      video_name: str = '', video_seconds: float | None = None) -> dict:
        "Save each prediction, with at most one alert incident per uploaded video."
        # One session = one incident; each frame remains in analyses.
        now = result.get('analyzed_at') or utc_now()
        overall = result['overall_status']
        incident_id, action = None, 'none'
        session = (video_session_id or '')[:128]
        video_name = (video_name or '')[:255]
        seconds = None if video_seconds is None else float(video_seconds)
        is_alert = overall in ALERT_STATES

        with self.connect() as conn:
            # Serialize the lookup + insert to avoid duplicate notifications.
            conn.execute('BEGIN IMMEDIATE')
            previous = None
            if session:
                previous = conn.execute('''
                    SELECT * FROM incidents
                    WHERE video_session_id = ?
                    ORDER BY id ASC LIMIT 1
                ''', (session,)).fetchone()

            if is_alert and previous:
                # Union the reported concerns over the whole video: a later vest
                # report must not overwrite an earlier helmet report, for example.
                def merge_flag(old, new):
                    values = {old, new}
                    if 'yes' in values:
                        return 'yes'
                    if 'unclear' in values:
                        return 'unclear'
                    return 'no' if 'no' in values else ('not_assessed' if 'not_assessed' in values else None)

                helmet = merge_flag(previous['helmet_violation'], result.get('helmet_violation'))
                vest = merge_flag(previous['vest_violation'], result.get('vest_violation'))
                boots = merge_flag(previous['boots_violation'], result.get('boots_violation'))
                aggregate = {'ppe_config': result.get('ppe_config'), 'overall_status': 'violation' if 'yes' in (helmet, vest, boots) else 'unclear',
                             'helmet_violation': helmet, 'vest_violation': vest, 'boots_violation': boots}
                issue_key, _, next_status, severity = issue_for_result(aggregate)
                reported = [footwear_label(result.get('ppe_config')) if name == 'boots' else name for name, value in (('helmet', helmet), ('vest', vest), ('boots', boots))
                            if value == 'yes']
                issue = ('Video PPE concerns: ' + ', '.join(reported)) if reported else 'Video PPE assessment unclear'
                # Never undo an explicit safety-manager resolution/dismissal.
                status = previous['status'] if previous['status'] in ('Resolved', 'Dismissed', 'Archived') else next_status
                incident_id = previous['id']
                action = 'grouped'
                conn.execute('''
                    UPDATE incidents
                    SET issue_key = ?, issue = ?, status = ?, severity = ?,
                        last_seen_at = ?, detection_count = detection_count + 1,
                        first_video_seconds = CASE
                            WHEN ? IS NULL THEN first_video_seconds
                            WHEN first_video_seconds IS NULL THEN ?
                            ELSE MIN(first_video_seconds, ?) END,
                        last_video_seconds = CASE
                            WHEN ? IS NULL THEN last_video_seconds
                            WHEN last_video_seconds IS NULL THEN ?
                            ELSE MAX(last_video_seconds, ?) END,
                        evidence_url = COALESCE(?, evidence_url),
                        worker_count = ?, processing_seconds = ?, model = ?,
                        helmet_violation = ?, vest_violation = ?, boots_violation = ?
                    WHERE id = ?
                ''', (issue_key, issue, status, severity, now,
                      seconds, seconds, seconds, seconds, seconds, seconds,
                      result.get('evidence_url'), result.get('worker_count'),
                      result.get('processing_seconds'), result.get('model'),
                      helmet, vest, boots, incident_id))

            elif is_alert:
                issue_key, issue, status, severity = issue_for_result(result)
                first_second = seconds
                if session:
                    issue = ('Video PPE concerns: ' + ', '.join(
                        (footwear_label(result.get('ppe_config')) if name == 'boots' else name) for name, flag in (
                            ('helmet', result.get('helmet_violation')),
                            ('vest', result.get('vest_violation')),
                            ('boots', result.get('boots_violation')),
                        ) if flag == 'yes')
                    ) if status == 'Open' else 'Video PPE assessment unclear'
                    earliest = conn.execute('''
                        SELECT MIN(video_seconds) AS first_second FROM analyses
                        WHERE video_session_id = ?
                    ''', (session,)).fetchone()['first_second']
                    if earliest is not None:
                        first_second = min(float(earliest), seconds) if seconds is not None else float(earliest)
                cur = conn.execute('''
                    INSERT INTO incidents (
                        issue_key, issue, status, severity, location, camera, source, model,
                        worker_count, helmet_violation, vest_violation, boots_violation,
                        processing_seconds, evidence_url, created_at, last_seen_at,
                        detection_count, video_session_id, video_name,
                        first_video_seconds, last_video_seconds
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?)
                ''', (issue_key, issue, status, severity,
                      result.get('location') or 'Manual upload',
                      result.get('camera') or 'UPLOAD', 'Simulation' if is_simulation(result.get('model')) else 'Ollama', result.get('model'),
                      result.get('worker_count'), result.get('helmet_violation'),
                      result.get('vest_violation'), result.get('boots_violation'),
                      result.get('processing_seconds'), result.get('evidence_url'),
                      now, now, session or None, video_name or None, first_second, seconds))
                incident_id = cur.lastrowid
                conn.execute('UPDATE incidents SET ppe_config_json=? WHERE id=?', (encode(result.get('ppe_config')), incident_id))
                action = 'created'
                conn.execute('''
                    INSERT INTO notifications(incident_id, is_read, created_at)
                    VALUES (?, 0, ?)
                ''', (incident_id, now))
                if session:
                    # Link compliant/failed frames recorded before the first alert.
                    conn.execute('''
                        UPDATE analyses SET incident_id = ?
                        WHERE video_session_id = ? AND incident_id IS NULL
                    ''', (incident_id, session))

            elif previous:
                # Even non-alert frames belong to the same video summary.
                incident_id = previous['id']
                action = 'linked'
                conn.execute('''
                    UPDATE incidents SET last_seen_at = ?,
                        last_video_seconds = CASE
                            WHEN ? IS NULL THEN last_video_seconds
                            WHEN last_video_seconds IS NULL THEN ?
                            ELSE MAX(last_video_seconds, ?) END
                    WHERE id = ?
                ''', (now, seconds, seconds, seconds, incident_id))

            cur = conn.execute('''
                INSERT INTO analyses (
                    analyzed_at, model, overall_status, helmet_violation, vest_violation,
                    boots_violation, worker_count, processing_seconds, location, camera,
                    source_type, video_session_id, video_name, video_seconds, evidence_url,
                    review_unclear_boots, incident_id, error_text, result_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ''', (now, result.get('model') or '', overall,
                  result.get('helmet_violation'), result.get('vest_violation'),
                  result.get('boots_violation'), result.get('worker_count') or 0,
                  result.get('processing_seconds'), result.get('location') or 'Manual upload',
                  result.get('camera') or 'UPLOAD', 'video_frame' if session else 'image',
                  session or None, video_name or None, seconds, result.get('evidence_url'),
                  int(bool(result.get('review_unclear_boots'))), incident_id,
                  result.get('error_text'), json.dumps(result, ensure_ascii=False)))
            analysis_id = cur.lastrowid
            conn.execute('UPDATE analyses SET ppe_config_json=? WHERE id=?', (encode(result.get('ppe_config')), analysis_id))
        return {'analysis_id': analysis_id, 'incident_id': incident_id,
                'incident_action': action}

    def save_failure(self, *, model: str, location: str, camera: str, message: str,
                     processing_seconds: float, video_session_id: str = '',
                     video_name: str = '', video_seconds: float | None = None, ppe_config=None):
        data = {
            'ppe_config': ppe_config,
            'model': model, 'overall_status': 'error', 'location': location,
            'camera': camera, 'worker_count': 0, 'processing_seconds': processing_seconds,
            'error_text': message[:500], 'analyzed_at': utc_now(),
        }
        return self.save_analysis(data, video_session_id=video_session_id,
                                  video_name=video_name, video_seconds=video_seconds)

    def import_browser_incidents(self, client_id: str, items: list, notifications: list) -> int:
        """Idempotent migration of *real* legacy browser incidents, not simulations."""
        client_id = ''.join(c for c in client_id[:128] if c.isalnum() or c in '-_')
        if not client_id:
            return 0
        read_flags = {}
        for item in notifications[:5000]:
            if isinstance(item, dict) and 'incidentId' in item:
                read_flags[str(item['incidentId'])] = bool(item.get('read'))
        imported = 0
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            for item in items[:5000]:
                if not isinstance(item, dict) or item.get('id') is None:
                    continue
                # Old real records identify the model and contain a known PPE issue.
                if not item.get('model') or not item.get('issue') or item.get('source') == 'Simulation' or is_simulation(item.get('model')):
                    continue
                legacy_key = f'{client_id}:{str(item["id"])[:80]}'
                if conn.execute('SELECT 1 FROM incidents WHERE legacy_key=?', (legacy_key,)).fetchone():
                    continue
                status = item.get('status', 'Open')
                if status not in INCIDENT_STATUSES:
                    status = 'Review'
                date = str(item.get('createdAt') or utc_now())[:64]
                cur = conn.execute('''
                    INSERT INTO incidents (
                        issue_key, issue, status, severity, location, camera, source, model,
                        worker_count, helmet_violation, vest_violation, boots_violation,
                        processing_seconds, evidence_url, created_at, last_seen_at,
                        detection_count, legacy_key
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)
                ''', ('legacy', str(item['issue'])[:255], status,
                      'High' if item.get('severity') == 'High' else 'Medium',
                      str(item.get('location') or 'Manual upload')[:100],
                      str(item.get('camera') or 'UPLOAD')[:100],
                      str(item.get('source') or 'Ollama')[:60],
                      str(item.get('model'))[:160], item.get('workerCount'),
                      item.get('helmetViolation'), item.get('vestViolation'),
                      item.get('bootsViolation'), item.get('processingSeconds'),
                      item.get('evidenceUrl'), date, date, legacy_key))
                if str(item['id']) in read_flags:
                    conn.execute('''
                        INSERT INTO notifications(incident_id,is_read,created_at)
                        VALUES (?,?,?)
                    ''', (cur.lastrowid, int(read_flags[str(item['id'])]), date))
                imported += 1
        return imported

    def update_status(self, incident_id: int, status: str) -> bool:
        if status not in INCIDENT_STATUSES:
            raise ValueError('Invalid incident status')
        with self.connect() as conn:
            previous = conn.execute('SELECT status FROM incidents WHERE id=?', (incident_id,)).fetchone()
            if not previous:
                return False
            cur = conn.execute('UPDATE incidents SET status=? WHERE id=?', (status, incident_id))
            if previous['status'] != status:
                conn.execute('''
                    INSERT INTO incident_reviews
                        (incident_id, action, finding, reviewer, notes, from_status, to_status, created_at)
                    VALUES (?, 'status_changed', NULL, 'Legacy API',
                            'Status changed using the earlier endpoint; reviewer not verified.', ?, ?, ?)
                ''', (incident_id, previous['status'], status, utc_now()))
            if cur.rowcount and status in ('Resolved', 'Dismissed', 'Archived'):
                conn.execute(
                    'DELETE FROM notifications WHERE incident_id=?',
                    (incident_id,)
                )
            return cur.rowcount > 0

    def delete_incident_notification(self, incident_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                'DELETE FROM notifications WHERE incident_id=?',
                (incident_id,)
            )
            return cur.rowcount > 0

    # PPE_ARCHIVE_HISTORY_V1
    def archive_incident(self, incident_id: int) -> bool:
        """Archive an active incident, retaining evidence and history."""
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            previous = conn.execute('SELECT status FROM incidents WHERE id=?', (incident_id,)).fetchone()
            cur = conn.execute(
                "UPDATE incidents SET status='Archived' "
                "WHERE id=? AND status IN ('Open', 'Review')",
                (incident_id,)
            )
            if cur.rowcount:
                conn.execute('''
                    INSERT INTO incident_reviews
                        (incident_id, action, finding, reviewer, notes, from_status, to_status, created_at)
                    VALUES (?, 'archived', NULL, 'Dashboard',
                            'Incident archived from the active list.', ?, 'Archived', ?)
                ''', (incident_id, previous['status'], utc_now()))
                conn.execute(
                    'DELETE FROM notifications WHERE incident_id=?',
                    (incident_id,)
                )
            return cur.rowcount > 0

    @staticmethod
    def _check_reviewer(reviewer: str) -> str:
        value = reviewer.strip()
        if not 1 <= len(value) <= 80:
            raise ValueError('Enter a reviewer name or initials (up to 80 characters).')
        return value

    def review_history(self, incident_id: int) -> dict | None:
        """Human findings stay separate from saved AI results and old incidents."""
        with self.connect() as conn:
            incident = conn.execute('SELECT status FROM incidents WHERE id=?', (incident_id,)).fetchone()
            if not incident:
                return None
            events = conn.execute('''
                SELECT id, action, finding, reviewer, notes, from_status, to_status, created_at
                FROM incident_reviews WHERE incident_id=? ORDER BY id DESC
            ''', (incident_id,)).fetchall()
        current_finding = None
        for event in events:
            if event['action'] == 'reopen' or (
                event['action'] == 'status_changed'
                and event['from_status'] in {'Resolved', 'Dismissed'}
                and event['to_status'] in {'Open', 'Review'}
            ):
                break
            if event['action'] == 'review':
                current_finding = event['finding']
                break
        return {
            'status': incident['status'],
            'currentFinding': current_finding,
            'history': [{
                'id': event['id'], 'action': event['action'], 'finding': event['finding'],
                'reviewer': event['reviewer'], 'notes': event['notes'],
                'fromStatus': event['from_status'], 'toStatus': event['to_status'],
                'createdAt': event['created_at'],
            } for event in events[:200]],
        }

    def record_review(self, incident_id: int, *, finding: str, reviewer: str, notes: str) -> dict | None:
        if finding not in {'confirmed', 'false_alert', 'inconclusive'}:
            raise ValueError('Choose a valid human review finding.')
        reviewer = self._check_reviewer(reviewer)
        notes = notes.strip()
        if not 8 <= len(notes) <= 1000:
            raise ValueError('Review notes must be between 8 and 1000 characters.')
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            incident = conn.execute('SELECT status FROM incidents WHERE id=?', (incident_id,)).fetchone()
            if not incident:
                return None
            old_status = incident['status']
            if old_status not in {'Open', 'Review'}:
                raise ValueError('Reopen this incident before recording another review.')
            conn.execute("UPDATE incidents SET status='Review' WHERE id=?", (incident_id,))
            conn.execute('''
                INSERT INTO incident_reviews
                    (incident_id, action, finding, reviewer, notes, from_status, to_status, created_at)
                VALUES (?, 'review', ?, ?, ?, ?, 'Review', ?)
            ''', (incident_id, finding, reviewer, notes, old_status, utc_now()))
        return self.review_history(incident_id)

    def review_action(self, incident_id: int, *, action: str, reviewer: str,
                      notes: str = '') -> dict | None:
        statuses = {'start': 'Review', 'resolve': 'Resolved',
                    'dismiss': 'Dismissed', 'reopen': 'Review'}
        if action not in statuses:
            raise ValueError('Invalid review action.')
        reviewer = self._check_reviewer(reviewer)
        notes = notes.strip()
        if len(notes) > 1000:
            raise ValueError('Action notes must be at most 1000 characters.')
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            incident = conn.execute('SELECT status FROM incidents WHERE id=?', (incident_id,)).fetchone()
            if not incident:
                return None
            old_status = incident['status']
            if action == 'start' and old_status != 'Open':
                raise ValueError('Only open incidents can start a review.')
            if action in {'resolve', 'dismiss'}:
                if old_status != 'Review':
                    raise ValueError('The incident must be Under Review before it can be closed.')
                events = conn.execute('''
                    SELECT action, finding, from_status, to_status FROM incident_reviews
                    WHERE incident_id=? ORDER BY id DESC
                ''', (incident_id,)).fetchall()
                finding = None
                for event in events:
                    if event['action'] == 'reopen' or (
                        event['action'] == 'status_changed'
                        and event['from_status'] in {'Resolved', 'Dismissed'}
                        and event['to_status'] in {'Open', 'Review'}
                    ):
                        break
                    if event['action'] == 'review':
                        finding = event['finding']
                        break
                required = 'confirmed' if action == 'resolve' else 'false_alert'
                if finding != required:
                    raise ValueError('Save the matching human review finding first.')
                if action == 'resolve' and len(notes) < 8:
                    raise ValueError('Describe the corrective action (at least 8 characters).')
            if action == 'reopen' and old_status not in {'Resolved', 'Dismissed'}:
                raise ValueError('Only resolved or dismissed incidents can be reopened.')
            status = statuses[action]
            conn.execute('UPDATE incidents SET status=? WHERE id=?', (status, incident_id))
            if action in {'resolve', 'dismiss'}:
                conn.execute('DELETE FROM notifications WHERE incident_id=?', (incident_id,))
            conn.execute('''
                INSERT INTO incident_reviews
                    (incident_id, action, finding, reviewer, notes, from_status, to_status, created_at)
                VALUES (?, ?, NULL, ?, ?, ?, ?, ?)
            ''', (incident_id, action, reviewer, notes, old_status, status, utc_now()))
        return self.review_history(incident_id)

    def mark_notification(self, notification_id: int, is_read: bool = True) -> bool:
        with self.connect() as conn:
            cur = conn.execute('UPDATE notifications SET is_read=? WHERE id=?',
                               (int(is_read), notification_id))
            return cur.rowcount > 0

    def mark_all_read(self, source='real'):
        with self.connect() as conn:
            conn.execute(f'UPDATE notifications SET is_read = 1 WHERE is_read = 0 AND incident_id IN (SELECT id FROM incidents WHERE {sql_scope(source)})')

    def incident_analyses(self, incident_id: int) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute('''
                SELECT id, analyzed_at, overall_status, video_seconds, evidence_url,
                       model, helmet_violation, vest_violation, boots_violation,
                       worker_count, result_json, ppe_config_json
                FROM analyses WHERE incident_id = ? ORDER BY id ASC
            ''', (incident_id,)).fetchall()
        frames = []
        for row in rows:
            frame = dict(row)
            frame['ppe_config'] = decode(frame.pop('ppe_config_json', None))
            raw_result = frame.pop('result_json', None)
            try:
                result = json.loads(raw_result) if raw_result else {}
            except (TypeError, ValueError):
                result = {}
            warnings = result.get('validation_warnings', []) if isinstance(result, dict) else []
            frame['validation_warnings'] = warnings if isinstance(warnings, list) else []
            # The original model response is retained in SQLite. Expose only the
            # individual fields needed for evidence review, including on older
            # records that have no saved worker list.
            saved_workers = result.get('workers') if isinstance(result, dict) else None
            workers = []
            if isinstance(saved_workers, list):
                for worker in saved_workers[:30]:
                    if not isinstance(worker, dict):
                        continue
                    position = worker.get('position')
                    if not isinstance(position, str) or not position.strip():
                        position = f'Worker {len(workers) + 1}'
                    position = position.strip()[:120]

                    def ppe_status(item):
                        value = worker.get(item)
                        if not isinstance(value, str):
                            return None
                        value = value.strip().lower()
                        return value if value in {'worn', 'missing', 'unclear', 'not_assessed'} else None

                    workers.append({
                        'position': position,
                        'helmet': ppe_status('helmet'),
                        'vest': ppe_status('vest'),
                        'boots': ppe_status('boots'),
                    })
            frame['workers'] = workers
            frames.append(frame)
        return frames

    def incident_for_report(self, incident_id: int) -> dict | None:
        """Return saved incident metadata without changing its review state."""
        with self.connect() as conn:
            row = conn.execute(
                'SELECT * FROM incidents WHERE id = ?', (incident_id,)
            ).fetchone()
        return dict(row) if row else None

    def analytics(self, period: str = '7', location: str = '',
                  *, reference_time: datetime | None = None, policy: str = 'all', source: str = 'real') -> dict:
        """Aggregate saved model attempts, not incidents or verified safety findings.

        A video can create many analysis rows but only one incident. All grouping
        and period boundaries use Singapore calendar dates (UTC+8).
        """
        if period not in {'7', '30', 'all'}:
            raise ValueError('Invalid analytics period.')
        today = (reference_time or datetime.now(SGT)).astimezone(SGT).date()
        clauses, params = [sql_scope(source)], []
        if period != 'all':
            start_day = today - timedelta(days=int(period) - 1)
            start_utc = datetime.combine(start_day, datetime.min.time(), SGT).astimezone(timezone.utc)
            clauses.append('analyzed_at >= ?')
            params.append(start_utc.isoformat())
        if location and location != 'All locations':
            clauses.append('location = ?')
            params.append(location)
        if policy == 'legacy':
            clauses.append('ppe_config_json IS NULL')
        elif policy in ('construction', 'demo', 'laboratory', 'custom'):
            clauses.append('ppe_config_json LIKE ?')
            params.append(f'%\"profile\": \"{policy}\"%')
        elif policy != 'all':
            raise ValueError('Invalid PPE profile.')
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        day_expr = ("to_char(analyzed_at::timestamptz AT TIME ZONE 'Asia/Singapore', 'YYYY-MM-DD')"
                    if self.use_postgres else "date(analyzed_at, '+8 hours')")
        month_expr = ("to_char(analyzed_at::timestamptz AT TIME ZONE 'Asia/Singapore', 'YYYY-MM')"
                      if self.use_postgres else "strftime('%Y-%m', analyzed_at, '+8 hours')")
        review_sql = "overall_status IN ('unclear', 'boots_unverified', 'error')"
        unclear_sql = "overall_status IN ('unclear', 'boots_unverified')"

        with self.connect() as conn:
            locations_available = [row['location'] for row in conn.execute(f'''
                SELECT DISTINCT location FROM analyses WHERE {sql_scope(source)} ORDER BY location COLLATE NOCASE
            ''').fetchall()]
            summary = conn.execute(f'''
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN overall_status='violation' THEN 1 ELSE 0 END) AS violations,
                       SUM(CASE WHEN {review_sql} THEN 1 ELSE 0 END) AS needs_review,
                       AVG(CASE WHEN processing_seconds >= 0 THEN processing_seconds END) AS avg_seconds,
                       MIN({day_expr}) AS first_day,
                       SUM(CASE WHEN helmet_violation='yes' THEN 1 ELSE 0 END) AS helmets,
                       SUM(CASE WHEN vest_violation='yes' THEN 1 ELSE 0 END) AS vests,
                       SUM(CASE WHEN boots_violation='yes' THEN 1 ELSE 0 END) AS boots,
                       SUM(CASE WHEN overall_status NOT IN ('error', 'no_workers')
                                     AND (helmet_violation='unclear'
                                          OR vest_violation='unclear'
                                          OR boots_violation='unclear')
                                THEN 1 ELSE 0 END) AS unclear_ppe
                FROM analyses {where}
            ''', params).fetchone()

            bucket = month_expr if period == 'all' else day_expr
            daily = conn.execute(f'''
                SELECT {bucket} AS bucket,
                       SUM(CASE WHEN overall_status='compliant' THEN 1 ELSE 0 END) AS compliant,
                       SUM(CASE WHEN overall_status='violation' THEN 1 ELSE 0 END) AS violation,
                       SUM(CASE WHEN {unclear_sql} THEN 1 ELSE 0 END) AS unclear,
                       SUM(CASE WHEN overall_status NOT IN
                                 ('compliant', 'violation', 'unclear', 'boots_unverified')
                                THEN 1 ELSE 0 END) AS other
                FROM analyses {where}
                GROUP BY {bucket} ORDER BY bucket
            ''', params).fetchall()
            places = conn.execute(f'''
                SELECT location, COUNT(*) AS total,
                       SUM(CASE WHEN overall_status='violation' THEN 1 ELSE 0 END) AS violations
                FROM analyses {where}
                GROUP BY location ORDER BY total DESC, location COLLATE NOCASE
            ''', params).fetchall()
            models = conn.execute(f'''
                SELECT model, COUNT(*) AS total,
                       AVG(CASE WHEN processing_seconds >= 0 THEN processing_seconds END) AS avg_seconds,
                       SUM(CASE WHEN {review_sql} THEN 1 ELSE 0 END) AS needs_review
                FROM analyses {where}
                GROUP BY model ORDER BY total DESC, model COLLATE NOCASE
            ''', params).fetchall()

        seen = {row['bucket']: row for row in daily}
        trend = []
        if period == 'all':
            # Monthly buckets avoid unreadable hundreds-of-day charts.
            first = summary['first_day']
            if first:
                year, month = map(int, first[:7].split('-'))
                while (year, month) <= (today.year, today.month):
                    key = f'{year:04d}-{month:02d}'
                    row = seen.get(key)
                    trend.append({'bucket': key, 'label': datetime(year, month, 1).strftime('%b %Y'),
                                  **{k: int(row[k] or 0) if row else 0
                                     for k in ('compliant', 'violation', 'unclear', 'other')}})
                    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        else:
            for offset in range(int(period) - 1, -1, -1):
                day = today - timedelta(days=offset)
                key = day.isoformat()
                row = seen.get(key)
                trend.append({'bucket': key, 'label': day.strftime('%d %b'),
                              **{k: int(row[k] or 0) if row else 0
                                 for k in ('compliant', 'violation', 'unclear', 'other')}})

        total = int(summary['total'] or 0)
        return {
            'period': period, 'source': source, 'location': location or 'All locations',
            'locations': locations_available,
            'summary': {
                'total': total,
                'violations': int(summary['violations'] or 0),
                'needsReview': int(summary['needs_review'] or 0),
                'avgSeconds': round(summary['avg_seconds'], 1) if summary['avg_seconds'] is not None else None,
            },
            'bucketType': 'month' if period == 'all' else 'day',
            'trend': trend,
            'categories': [
                {'name': 'Helmet', 'count': int(summary['helmets'] or 0)},
                {'name': 'Safety vest', 'count': int(summary['vests'] or 0)},
                {'name': 'Boots', 'count': int(summary['boots'] or 0)},
                {'name': 'Unclear PPE', 'count': int(summary['unclear_ppe'] or 0)},
            ],
            'locationComparison': [{
                'location': row['location'], 'total': int(row['total']),
                'violations': int(row['violations'] or 0),
                'violationRate': round(100 * (row['violations'] or 0) / row['total'], 1),
            } for row in places],
            'modelComparison': [{
                'model': row['model'], 'total': int(row['total']),
                'avgSeconds': round(row['avg_seconds'], 1) if row['avg_seconds'] is not None else None,
                'needsReview': int(row['needs_review'] or 0),
            } for row in models],
        }

    def state(self, source='real') -> dict:
        scope = sql_scope(source)
        day_expr = ("to_char(analyzed_at::timestamptz AT TIME ZONE 'Asia/Singapore', 'YYYY-MM-DD')"
                    if self.use_postgres else "date(analyzed_at, '+8 hours')")
        with self.connect() as conn:
            incidents = conn.execute(f'''
                SELECT * FROM incidents WHERE {scope} ORDER BY last_seen_at DESC, id DESC
            ''').fetchall()
            notifications = conn.execute(f'''
                SELECT n.* FROM notifications n JOIN incidents i ON i.id=n.incident_id
                WHERE {sql_scope(source, 'i.model')} ORDER BY n.created_at DESC, n.id DESC
            ''').fetchall()
            groups = conn.execute(f'''
                SELECT overall_status, COUNT(*) AS count,
                       COALESCE(SUM(worker_count), 0) AS workers
                FROM analyses WHERE {scope} GROUP BY overall_status
            ''').fetchall()
            daily = conn.execute(f'''
                SELECT {day_expr} AS day,
                       SUM(CASE WHEN overall_status='compliant' THEN 1 ELSE 0 END) AS good,
                       SUM(CASE WHEN overall_status='violation' THEN 1 ELSE 0 END) AS bad
                FROM analyses
                WHERE {scope} AND overall_status IN ('compliant','violation')
                GROUP BY {day_expr}
            ''').fetchall()
        counts = {row['overall_status']: row['count'] for row in groups}
        total_observations = sum(row['workers'] for row in groups if row['overall_status'] != 'error')
        compliant = counts.get('compliant', 0)
        violations = counts.get('violation', 0)
        decisive = compliant + violations
        today = datetime.now(SGT).date()
        daily_lookup = {row['day']: row for row in daily}
        trend = []
        for offset in range(6, -1, -1):
            date = today - timedelta(days=offset)
            day = daily_lookup.get(date.isoformat())
            good = int(day['good']) if day else 0
            bad = int(day['bad']) if day else 0
            trend.append({'day': date.strftime('%a'), 'date': date.isoformat(),
                          'rate': round(good * 100 / (good + bad), 1) if good + bad else None,
                          'decisive': good + bad})
        items = []
        for row in incidents:
            d = dict(row)
            date = d['created_at']
            try:
                local = datetime.fromisoformat(date.replace('Z', '+00:00')).astimezone(SGT)
                time_str = local.strftime('%H:%M')
            except (ValueError, TypeError):
                time_str = '—'
            items.append({
                'ppe_config': decode(d.get('ppe_config_json')),
                'id': d['id'], 'issue': d['issue'], 'status': d['status'],
                'severity': d['severity'], 'location': d['location'], 'camera': d['camera'],
                'source': d['source'], 'simulated': is_simulation(d['model']), 'model': d['model'], 'workerCount': d['worker_count'],
                'helmetViolation': d['helmet_violation'], 'vestViolation': d['vest_violation'],
                'bootsViolation': d['boots_violation'], 'processingSeconds': d['processing_seconds'],
                'evidenceUrl': d['evidence_url'], 'createdAt': d['created_at'], 'time': time_str,
                'lastSeenAt': d['last_seen_at'], 'detectionCount': d['detection_count'],
                'videoName': d['video_name'], 'firstVideoSecond': d['first_video_seconds'],
                'lastVideoSecond': d['last_video_seconds'], 'legacy': bool(d['legacy_key']),
                'confidence': None,
            })
        note = {
            'compliant': compliant, 'violations': violations,
            'unclear': counts.get('unclear', 0),
            'bootsUnverified': counts.get('boots_unverified', 0),
            'noWorkers': counts.get('no_workers', 0),
            'failed': counts.get('error', 0),
            'analyses': sum(counts.values()),
            'workerObservations': total_observations,
            'complianceRate': round(100 * compliant / decisive, 1) if decisive else None,
            'decisive': decisive,
            'incidents': len(incidents),
            'activeIncidents': sum(1 for i in incidents if i['status'] in ('Open', 'Review')),
        }
        return {
            'source': source, 'items': items,
            'notifications': [{
                'id': f'notification-{n["id"]}', 'incidentId': n['incident_id'],
                'read': bool(n['is_read']), 'createdAt': n['created_at'],
            } for n in notifications],
            'statistics': note, 'trend': trend,
        }
