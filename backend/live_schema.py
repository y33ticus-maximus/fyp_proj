"""Additive SQLite schema for live PPE monitoring."""

from contextlib import closing
import sqlite3


INCIDENT_COLUMNS = {
    "monitoring_session_id":
        "TEXT REFERENCES monitoring_sessions(id)",
    "episode_id": "TEXT",
    "episode_state": "TEXT",
    "episode_started_at": "TEXT",
    "episode_last_flagged_at": "TEXT",
    "episode_ended_at": "TEXT",
    "consecutive_compliant_count":
        "INTEGER NOT NULL DEFAULT 0",
    "origin_type": "TEXT",
}

ANALYSIS_COLUMNS = {
    "monitoring_session_id":
        "TEXT REFERENCES monitoring_sessions(id)",
    "captured_at": "TEXT",
    "capture_mode": "TEXT",
    "frame_sequence": "INTEGER",
}


def migrate_live_schema(db_path):
    """Idempotently upgrade an existing PPE database."""

    with closing(sqlite3.connect(db_path, timeout=30)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")

        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS monitoring_sessions (
                    id TEXT PRIMARY KEY,
                    camera TEXT NOT NULL,
                    location TEXT NOT NULL,
                    model TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    status TEXT NOT NULL DEFAULT 'running'
                        CHECK(status IN (
                            'running', 'interrupted', 'stopped'
                        )),
                    sampling_interval_seconds INTEGER NOT NULL
                        CHECK(sampling_interval_seconds BETWEEN 1 AND 300),
                    last_successful_analysis_at TEXT,
                    last_heartbeat_at TEXT
                )
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS session_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    monitoring_session_id TEXT NOT NULL
                        REFERENCES monitoring_sessions(id),
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '{}',
                    incident_id INTEGER
                        REFERENCES incidents(id) ON DELETE SET NULL
                )
            """)

            for table, additions in (
                ("incidents", INCIDENT_COLUMNS),
                ("analyses", ANALYSIS_COLUMNS),
            ):
                existing = {
                    row[1]
                    for row in conn.execute(
                        f"PRAGMA table_info({table})"
                    )
                }

                for column, declaration in additions.items():
                    if column not in existing:
                        conn.execute(
                            f"ALTER TABLE {table} "
                            f"ADD COLUMN {column} {declaration}"
                        )

            # Classify older incidents without changing their status.
            conn.execute("""
                UPDATE incidents
                SET origin_type =
                    CASE
                        WHEN legacy_key IS NOT NULL
                            THEN 'legacy'
                        WHEN video_session_id IS NOT NULL
                            THEN 'uploaded_video'
                        ELSE 'uploaded_image'
                    END
                WHERE origin_type IS NULL
            """)

            indexes = [
                """CREATE UNIQUE INDEX IF NOT EXISTS
                   ux_incidents_episode
                   ON incidents(episode_id)
                   WHERE episode_id IS NOT NULL""",

                """CREATE INDEX IF NOT EXISTS
                   ix_incidents_monitoring_session
                   ON incidents(
                       monitoring_session_id, episode_state, id
                   )""",

                """CREATE INDEX IF NOT EXISTS
                   ix_analyses_monitoring_session
                   ON analyses(
                       monitoring_session_id, captured_at
                   )""",

                """CREATE UNIQUE INDEX IF NOT EXISTS
                   ux_analyses_session_sequence
                   ON analyses(
                       monitoring_session_id, frame_sequence
                   )
                   WHERE monitoring_session_id IS NOT NULL
                     AND frame_sequence IS NOT NULL""",

                """CREATE INDEX IF NOT EXISTS
                   ix_session_events_time
                   ON session_events(
                       monitoring_session_id, occurred_at
                   )""",
            ]

            for statement in indexes:
                conn.execute(statement)

            conn.commit()

        except BaseException:
            conn.rollback()
            raise
