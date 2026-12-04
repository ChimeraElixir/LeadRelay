import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("watcher_preflight.py")


class PreflightTests(unittest.TestCase):
    def test_deleted_held_database_blocks_without_recreation(self):
        import buyer_context
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal, db, config = root / "journal.json", root / "context.sqlite", root / "config.json"
            journal.write_text(json.dumps({"leads": [{"username": "test_buyer"}]}))
            buyer_context.cmd_sync(db, journal)
            buyer_context.cmd_control(db, "test_buyer", "human_owned", "synthetic hold")
            self.assertFalse(buyer_context.cmd_show(db, "test_buyer")["control"]["automation_allowed"])
            db.unlink()
            config.write_text(json.dumps({"journal": str(journal), "db": str(db)}))
            proc = subprocess.run([sys.executable, str(SCRIPT), "--config", str(config)], capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["status"], "TIXSELLER_CONTEXT_BLOCKED")
            self.assertNotIn("TIXSELLER_CONTEXT_READY", proc.stdout)
            self.assertFalse(db.exists())

    def test_empty_database_blocks_without_initialization(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal, db, config = root / "journal.json", root / "context.sqlite", root / "config.json"
            journal.write_text('{}')
            db.touch()
            config.write_text(json.dumps({"journal": str(journal), "db": str(db)}))
            proc = subprocess.run([sys.executable, str(SCRIPT), "--config", str(config)], capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["status"], "TIXSELLER_CONTEXT_BLOCKED")
            self.assertEqual(db.read_bytes(), b'')

    def test_missing_buyers_table_is_not_recreated(self):
        import buyer_context
        import sqlite3
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal, db, config = root / "journal.json", root / "context.sqlite", root / "config.json"
            journal.write_text('{}')
            buyer_context.cmd_sync(db, journal)
            with sqlite3.connect(db) as conn:
                conn.execute("DROP TABLE buyers")
            config.write_text(json.dumps({"journal": str(journal), "db": str(db)}))
            proc = subprocess.run([sys.executable, str(SCRIPT), "--config", str(config)], capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["status"], "TIXSELLER_CONTEXT_BLOCKED")
            with sqlite3.connect(db) as conn:
                self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='buyers'").fetchone())

    def test_existing_database_with_uri_characters(self):
        import buyer_context
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal, db, config = root / "journal.json", root / "context ?#%.sqlite", root / "config.json"
            journal.write_text('{}')
            buyer_context.cmd_sync(db, journal)
            config.write_text(json.dumps({"journal": str(journal), "db": str(db)}))
            proc = subprocess.run([sys.executable, str(SCRIPT), "--config", str(config)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"], "TIXSELLER_CONTEXT_READY")

    def test_sync_and_idempotence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal = root / "journal.json"
            db = root / "context.sqlite"
            config = root / "config.json"
            journal.write_text(json.dumps({"handled_messages": [{"username": "test_buyer", "event_id": "event1", "text": "private synthetic text"}]}))
            config.write_text(json.dumps({"journal": str(journal), "db": str(db)}))
            import buyer_context
            buyer_context.cmd_sync(db, journal)
            results = []
            for _ in range(2):
                proc = subprocess.run([sys.executable, str(SCRIPT), "--config", str(config)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                results.append(json.loads(proc.stdout))
            self.assertEqual(results[0], results[1])
            self.assertEqual(results[0]["status"], "TIXSELLER_CONTEXT_READY")
            self.assertEqual(results[0]["database"], str(db))
            self.assertEqual(results[0]["buyers_total"], 1)
            self.assertGreater(results[0]["records_total"], 0)
            for key in ("sources_total", "events_total", "pending_items_total"):
                self.assertGreaterEqual(results[0][key], 0)
            self.assertIsInstance(results[0]["actionable_holds"], list)
            self.assertNotIn("private synthetic text", json.dumps(results[0]))

    def test_manual_hold_survives_and_config_is_read_fresh(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal, db, config = root / "journal.json", root / "context.sqlite", root / "config.json"
            journal.write_text(json.dumps({"handled_messages": [{"username": "test_buyer", "event_id": "event1"}]}))
            config.write_text(json.dumps({"journal": str(journal), "db": str(db)}))
            import buyer_context
            buyer_context.cmd_sync(db, journal)
            command = [sys.executable, str(SCRIPT), "--config", str(config)]
            self.assertEqual(subprocess.run(command, capture_output=True).returncode, 0)
            buyer_context.cmd_control(db, "test_buyer", "human_owned", "synthetic hold")
            proc = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            holds = json.loads(proc.stdout)["actionable_holds"]
            self.assertEqual(len(holds), 1)
            self.assertEqual(holds[0]["control_state"], "human_owned")
            self.assertEqual(holds[0]["control_reason"], "synthetic hold")
            new_db = root / "other.sqlite"
            buyer_context.cmd_sync(new_db, journal)
            config.write_text(json.dumps({"journal": str(journal), "db": str(new_db)}))
            proc = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["database"], str(new_db))

    def test_failures_block_without_damaging_database_or_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal, db, config = root / "journal.json", root / "context.sqlite", root / "config.json"
            source = json.dumps({"handled_messages": [{"username": "test_buyer", "event_id": "event1"}]})
            journal.write_text(source)
            valid = {"journal": str(journal), "db": str(db)}
            config.write_text(json.dumps(valid))
            import buyer_context
            buyer_context.cmd_sync(db, journal)
            command = [sys.executable, str(SCRIPT), "--config", str(config)]
            self.assertEqual(subprocess.run(command, capture_output=True).returncode, 0)
            before = db.read_bytes()
            configs = ["{", "[]", json.dumps({"journal": str(journal)}),
                       json.dumps({"journal": str(journal), "db": "relative"}),
                       json.dumps({"journal": str(journal), "db": str(journal)}),
                       json.dumps({"journal": str(journal), "db": None})]
            alias = root / "alias"
            alias.hardlink_to(journal)
            configs.append(json.dumps({"journal": str(journal), "db": str(alias)}))
            for content in configs:
                config.write_text(content)
                proc = subprocess.run(command, capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(json.loads(proc.stdout)["status"], "TIXSELLER_CONTEXT_BLOCKED")
                self.assertEqual(db.read_bytes(), before)
                self.assertEqual(journal.read_text(), source)
            config.unlink()
            proc = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["status"], "TIXSELLER_CONTEXT_BLOCKED")
            config.write_text(json.dumps(valid))
            journal.write_text('{"secret synthetic payload":')
            proc = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["status"], "TIXSELLER_CONTEXT_BLOCKED")
            self.assertNotIn("secret synthetic payload", proc.stdout)
            self.assertEqual(db.read_bytes(), before)

    def test_sqlite_failure_is_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal, db, config = root / "journal", root / "db", root / "config"
            journal.write_text('{}')
            db.write_text('not a sqlite database')
            config.write_text(json.dumps({"journal": str(journal), "db": str(db)}))
            proc = subprocess.run([sys.executable, str(SCRIPT), "--config", str(config)], capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["status"], "TIXSELLER_CONTEXT_BLOCKED")
            self.assertEqual(db.read_text(), 'not a sqlite database')


if __name__ == "__main__":
    unittest.main()
