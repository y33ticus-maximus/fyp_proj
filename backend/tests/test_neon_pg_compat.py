"""PostgreSQL adaptation checks that do not require external Neon credentials."""

from pg_compat import PostgresCompatConnection, CompatRow


class FakeCursor:
    rowcount = 1
    def fetchone(self):
        return {'id': 42}
    def fetchall(self):
        return [{'id': 42, 'status': 'Open'}]
    def __iter__(self):
        return iter(self.fetchall())


class FakeConnection:
    def __init__(self):
        self.calls = []
    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return FakeCursor()


def test_pg_insert_named_placeholders_and_lastrowid():
    db = FakeConnection()
    wrapped = PostgresCompatConnection(db)
    cur = wrapped.execute('INSERT INTO incidents(issue_key, issue) VALUES (:k, :issue)',
                          {'k':'helmet', 'issue':'Missing helmet'})
    assert cur.lastrowid == 42
    assert 'RETURNING id' in db.calls[0][0]
    assert '%(k)s' in db.calls[0][0]
    assert db.calls[0][1]['issue'] == 'Missing helmet'


def test_pg_positional_placeholders_and_rows():
    db = FakeConnection()
    wrapped = PostgresCompatConnection(db)
    rows = wrapped.execute('SELECT id, status FROM incidents WHERE id=?', (42,)).fetchall()
    assert '%s' in db.calls[0][0]
    assert rows[0][0] == 42
    assert rows[0]['status'] == 'Open'
    assert dict(rows[0]) == {'id': 42, 'status': 'Open'}


def test_pg_write_lock_serializes_like_sqlite():
    db = FakeConnection()
    PostgresCompatConnection(db).execute('BEGIN IMMEDIATE')
    assert 'pg_advisory_xact_lock' in db.calls[0][0]


def test_pg_min_max_sqlite_translation():
    db = FakeConnection()
    wrapped = PostgresCompatConnection(db)
    wrapped.execute('UPDATE incidents SET first_video_seconds=MIN(first_video_seconds, ?), last_video_seconds=MAX(last_video_seconds, ?) WHERE id=?', (1,2,3))
    assert 'LEAST(first_video_seconds, %s)' in db.calls[0][0]
    assert 'GREATEST(last_video_seconds, %s)' in db.calls[0][0]
