"""Offline tests for reliable Telegram notifications. No real Telegram traffic."""
import importlib.util
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

SOURCE = Path(__file__).with_name("telegram_notifier.py")
spec = importlib.util.spec_from_file_location("telegram_notifier_for_tests", SOURCE)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class FakeClient:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        return self.response


class TelegramQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        db_path = self.root / "ppe.sqlite3"
        with sqlite3.connect(db_path) as conn:
            conn.execute("""
                CREATE TABLE incidents(
                    id INTEGER PRIMARY KEY,
                    legacy_key TEXT,
                    helmet_violation TEXT, vest_violation TEXT,
                    boots_violation TEXT, issue TEXT, location TEXT,
                    camera TEXT, worker_count INTEGER, created_at TEXT,
                    evidence_url TEXT, model TEXT, status TEXT DEFAULT 'Review'
                )
            """)
        with patch.dict(os.environ, {
            "TELEGRAM_ENABLED": "true", "TELEGRAM_BOT_TOKEN": "TEST_TOKEN",
            "TELEGRAM_CHAT_ID": "1234", "TELEGRAM_INCLUDE_EVIDENCE": "false",
        }):
            self.notifier = module.TelegramIncidentNotifier(db_path, self.root)
        self.notifier._configure()

    def create_incident(self, incident_id=1):
        with self.notifier._connect() as conn:
            conn.execute("""
                INSERT INTO incidents(
                    id, helmet_violation, vest_violation, boots_violation,
                    issue, location, camera, worker_count, created_at, status
                ) VALUES (?, 'yes','no','no','No helmet','Test Site','CAM-01',
                          1,'2026-12-08T01:00:00+00:00','Review')
            """, (incident_id,))
        return incident_id

    def status(self, incident_id=1):
        with self.notifier._connect() as conn:
            return dict(conn.execute(
                "SELECT * FROM telegram_alert_outbox WHERE incident_id=?",
                (incident_id,),
            ).fetchone())

    def test_queue_success_and_no_duplicate_group_alert(self):
        self.create_incident()
        row = self.notifier._claim()
        self.assertEqual(self.status()["status"], "sending")
        self.assertEqual(self.status()["attempts"], 1)
        client = FakeClient(httpx.Response(200, json={
            "ok": True, "result": {"message_id": 993}
        }))
        with patch.object(module.httpx, "Client", return_value=client):
            delivery = self.notifier._send(row)
        self.notifier._finish(1, None, delivery)
        self.assertEqual(self.status()["status"], "sent")
        self.assertEqual(self.status()["telegram_message_id"], 993)
        self.assertEqual(self.status()["delivery_method"], "sendMessage")
        with self.notifier._connect() as conn:
            conn.execute("UPDATE incidents SET helmet_violation='yes' WHERE id=1")
        self.assertIsNone(self.notifier._claim())
        self.assertEqual(self.notifier.delivery_status()["counts"]["sent"], 1)

    def test_saved_evidence_is_sent_as_photo(self):
        self.create_incident()
        filename = "a" * 32 + ".jpg"
        (self.root / filename).write_bytes(b"fake-jpeg-for-mocked-api")
        with self.notifier._connect() as conn:
            conn.execute(
                "UPDATE incidents SET evidence_url=? WHERE id=1",
                ("/api/evidence/" + filename,),
            )
        self.notifier.include_evidence = True
        row = self.notifier._claim()
        client = FakeClient(httpx.Response(200, json={
            "ok": True, "result": {"message_id": 1001}
        }))
        with patch.object(module.httpx, "Client", return_value=client):
            delivery = self.notifier._send(row)
        self.notifier._finish(1, None, delivery)
        self.assertTrue(client.calls)
        self.assertTrue(client.calls[0][0].endswith("/sendPhoto"))
        self.assertEqual(self.status()["delivery_method"], "sendPhoto")

    def test_first_definite_video_flag_queues_once(self):
        with self.notifier._connect() as conn:
            conn.execute("""
                INSERT INTO incidents(
                    id, helmet_violation, vest_violation, boots_violation,
                    issue, location, camera, worker_count, created_at, status
                ) VALUES (1,'unclear','no','no','Unclear','Test Site','VID-1',
                          1,'2026-12-08T01:00:00+00:00','Review')
            """)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM telegram_alert_outbox").fetchone()[0],
                0,
            )
            conn.execute("UPDATE incidents SET helmet_violation='yes' WHERE id=1")
            conn.execute("UPDATE incidents SET vest_violation='yes' WHERE id=1")
        self.assertEqual(self.status()["status"], "pending")
        self.assertEqual(self.notifier.delivery_status()["counts"]["pending"], 1)

    def test_connection_failure_is_retryable(self):
        self.create_incident()
        row = self.notifier._claim()
        client = FakeClient(error=httpx.ConnectError("refused"))
        with patch.object(module.httpx, "Client", return_value=client):
            with self.assertRaises(module.RetryableDeliveryError) as cm:
                self.notifier._send(row)
        self.notifier._finish(1, cm.exception)
        self.assertEqual(self.status()["status"], "pending")
        self.assertEqual(self.status()["attempts"], 1)
        self.assertGreater(self.status()["due_at"], 0)

    def test_rate_limit_respects_retry_after(self):
        self.create_incident()
        row = self.notifier._claim()
        client = FakeClient(httpx.Response(429, json={
            "ok": False, "error_code": 429,
            "parameters": {"retry_after": 60}
        }))
        with patch.object(module.httpx, "Client", return_value=client):
            with self.assertRaises(module.RetryableDeliveryError) as cm:
                self.notifier._send(row)
        self.assertEqual(cm.exception.retry_after, 60)
        self.notifier._finish(1, cm.exception)
        self.assertEqual(self.status()["status"], "pending")

    def test_read_timeout_is_uncertain_no_retry(self):
        self.create_incident()
        row = self.notifier._claim()
        client = FakeClient(error=httpx.ReadTimeout("lost response"))
        with patch.object(module.httpx, "Client", return_value=client):
            with self.assertRaises(module.UncertainDeliveryError) as cm:
                self.notifier._send(row)
        self.notifier._finish(1, cm.exception)
        self.assertEqual(self.status()["status"], "uncertain")
        self.assertIsNone(self.notifier._claim())

    def test_bad_credentials_is_failed(self):
        self.create_incident()
        row = self.notifier._claim()
        client = FakeClient(httpx.Response(403, json={"ok": False}))
        with patch.object(module.httpx, "Client", return_value=client):
            with self.assertRaises(module.PermanentDeliveryError) as cm:
                self.notifier._send(row)
        self.notifier._finish(1, cm.exception)
        self.assertEqual(self.status()["status"], "failed")

    def test_abandoned_send_is_uncertain_after_restart(self):
        self.create_incident()
        self.notifier._claim()
        self.notifier._configure()
        self.assertEqual(self.status()["status"], "uncertain")
        self.assertIsNone(self.notifier._claim())


if __name__ == "__main__":
    unittest.main(verbosity=2)
