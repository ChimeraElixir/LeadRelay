"""Unit tests for buyer_context CLI and SQLite store."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT_PATH = Path(__file__).with_name("buyer_context.py")


class BuyerContextTestCase(unittest.TestCase):
    """Test harness using isolated temporary directories and synthetic buyers."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.db_path = self.root / "buyer_context.sqlite3"

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def run_cli(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--db", str(self.db_path), *args],
            capture_output=True,
            text=True,
        )
        if check and proc.returncode != 0:
            self.fail(
                f"CLI failed ({proc.returncode}): {' '.join(args)}\n"
                f"STDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
            )
        return proc

    def write_json(self, name: str, payload: object) -> Path:
        path = self.root / name
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return path

    def test_runtime_commands_do_not_create_missing_database(self) -> None:
        record = self.write_json("record.json", {"username": "buyer_test", "event_id": "evt", "observed_at": "2026-01-01T00:00:00+00:00", "direction": "incoming", "author": "buyer_test", "provenance": "test"})
        for args in (("show", "buyer_test"), ("list",), ("record", "--file", str(record)), ("control", "buyer_test", "--state", "human_owned", "--reason", "hold")):
            with self.subTest(args=args):
                self.db_path.unlink(missing_ok=True)
                proc = self.run_cli(*args, check=False)
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(self.db_path.exists())
                self.assertFalse(json.loads(proc.stderr)["ok"])

    def test_runtime_commands_reject_empty_database(self) -> None:
        record = self.write_json("record.json", {"username": "buyer_test", "event_id": "evt", "observed_at": "2026-01-01T00:00:00+00:00", "direction": "incoming", "author": "buyer_test", "provenance": "test"})
        self.db_path.touch()
        for args in (("show", "buyer_test"), ("list",), ("record", "--file", str(record)), ("control", "buyer_test", "--state", "human_owned", "--reason", "hold")):
            with self.subTest(args=args):
                proc = self.run_cli(*args, check=False)
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(json.loads(proc.stderr)["ok"])
                self.assertEqual(self.db_path.read_bytes(), b'')

    def test_sync_links_public_and_dm_by_case_insensitive_username_and_isolates_others(self) -> None:
        journal = {
            "account": "ChimeraElixir",
            "handled_messages": [
                {
                    "username": "Buyer_Alpha",
                    "event_id": "$evt_alpha_1",
                    "text": "Interested in Mumbai pass",
                    "conversation_url": "https://chat.reddit.com/room/!roomAlpha%3Areddit.com",
                    "status": "answered",
                }
            ],
            "public_response_intents": [
                {
                    "username": "buyer_alpha",
                    "target_id": "t3_post1",
                    "url": "https://www.reddit.com/r/fredagain_india/comments/post1/wtb/",
                    "reply_id": "t1_rep1",
                    "reply_url": "https://www.reddit.com/r/fredagain_india/comments/post1/comment/rep1/",
                    "verified_author": "ChimeraElixir",
                    "text": "I have 2 GA for 8 Dec, Mumbai. DM if interested.",
                    "status": "verified",
                },
                {
                    "username": "buyer_beta",
                    "target_id": "t3_post2",
                    "url": "https://www.reddit.com/r/bangaloreTechno/comments/post2/comment/c2/",
                    "reply_id": "t1_rep2",
                    "reply_url": "https://www.reddit.com/r/bangaloreTechno/comments/post2/comment/rep2/",
                    "verified_author": "ChimeraElixir",
                    "text": "I have 2 GA+ for 12 Dec, Bangalore. DM if interested.",
                    "status": "verified",
                },
            ],
        }
        jpath = self.write_json("journal.json", journal)
        sync_out = json.loads(self.run_cli("sync", "--journal", str(jpath)).stdout)
        self.assertTrue(sync_out["ok"])
        self.assertEqual(sync_out["buyers_total"], 2)

        alpha = json.loads(self.run_cli("show", "BUYER_ALPHA").stdout)
        self.assertEqual(alpha["buyer"]["canonical_username"], "buyer_alpha")
        self.assertEqual(set(alpha["buyer"]["observed_spellings"]), {"Buyer_Alpha", "buyer_alpha"})
        self.assertEqual(
            [s["url"] for s in alpha["sources"]["dm_rooms"]],
            ["https://chat.reddit.com/room/!roomAlpha%3Areddit.com"],
        )
        self.assertEqual(
            [s["url"] for s in alpha["sources"]["public_targets"]],
            ["https://www.reddit.com/r/fredagain_india/comments/post1/wtb/"],
        )
        self.assertEqual(
            [s["url"] for s in alpha["sources"]["public_replies"]],
            ["https://www.reddit.com/r/fredagain_india/comments/post1/comment/rep1/"],
        )

        beta = json.loads(self.run_cli("show", "buyer_beta").stdout)
        self.assertEqual(beta["sources"]["dm_rooms"], [])
        self.assertEqual(len(beta["sources"]["public_targets"]), 1)

    def test_sync_is_idempotent_and_preserves_multiple_threads_and_legacy_urls(self) -> None:
        journal = {
            "public_response_intents": [
                {
                    "username": "buyer_multi",
                    "target_id": "t1_c1",
                    "url": "https://www.reddit.com/r/bangaloreTechno/comments/mega/comment/c1/",
                    "reply_id": "t1_r1",
                    "reply_url": "https://www.reddit.com/r/bangaloreTechno/comments/mega/comment/r1/",
                    "text": "Offer 1",
                }
            ],
            "discovery_pending_clarifications": [
                {
                    "username": "buyer_multi",
                    "target": "t3_post_other",
                    "reason": "Crossposted request in second thread",
                }
            ],
            "handled_messages": [
                {
                    "username": "buyer_multi",
                    "event_id": "$evt_m1",
                    "conversation_url": "https://chat.reddit.com/room/!legacyRoom%3Areddit.com",
                    "text": "Hi",
                }
            ],
        }
        jpath = self.write_json("journal.json", journal)
        first = json.loads(self.run_cli("sync", "--journal", str(jpath)).stdout)
        second = json.loads(self.run_cli("sync", "--journal", str(jpath)).stdout)
        self.assertEqual(second["buyers_added"], 0)
        self.assertEqual(second["sources_added"], 0)
        self.assertEqual(second["records_added"], 0)
        self.assertEqual(second["events_added"], 0)
        self.assertEqual(first["sources_total"], second["sources_total"])

        view = json.loads(self.run_cli("show", "buyer_multi").stdout)
        target_ids = {s["target_id"] for s in view["sources"]["public_targets"]}
        self.assertEqual(target_ids, {"t1_c1", "t3_post_other"})
        self.assertEqual(
            view["sources"]["dm_rooms"][0]["url"],
            "https://chat.reddit.com/room/!legacyRoom%3Areddit.com",
        )

    def test_invalidated_outgoing_escalation_not_pending_while_active_escalation_is_pending(self) -> None:
        journal = {
            "owner_escalations": [
                {
                    "username": "buyer_false_alarm",
                    "conversation_url": "https://www.reddit.com/chat/room/!roomFalse%3Areddit.com",
                    "question": "Manual message mistakenly escalated earlier",
                    "intent": "Invalid escalation dismissed; preserve owner manual message.",
                    "status": "sent_telegram_cli_success",
                    "verified_sender": "ChimeraElixir",
                    "message_direction": "outgoing",
                    "telegram_message_id": "9001",
                },
                {
                    "username": "buyer_real_esc",
                    "conversation_url": "https://www.reddit.com/chat/room/!roomReal%3Areddit.com",
                    "question": "Where are you located?",
                    "incoming_event_ids": ["$evt_esc_1"],
                    "verified_sender": "buyer_real_esc",
                    "message_direction": "incoming",
                    "timestamps_utc": ["2026-12-04T08:48:37.435Z"],
                    "status": "sent_telegram_cli_success",
                    "telegram_message_id": "9002",
                },
                {
                    "username": "buyer_real_esc",
                    "conversation_url": "https://www.reddit.com/chat/room/!roomReal%3Areddit.com",
                    "question": "Earlier manual seller message",
                    "intent": "Invalid escalation dismissed; await newer buyer reply.",
                    "status": "sent_telegram_cli_success",
                    "verified_sender": "ChimeraElixir",
                    "message_direction": "outgoing",
                    "telegram_message_id": "9003",
                },
            ]
        }
        jpath = self.write_json("esc_journal.json", journal)
        self.run_cli("sync", "--journal", str(jpath))

        false_alarm = json.loads(self.run_cli("show", "buyer_false_alarm").stdout)
        self.assertEqual(false_alarm["pending_items"], [])
        self.assertEqual(len(false_alarm["historical_items"]), 1)
        self.assertEqual(false_alarm["historical_items"][0]["status"], "invalidated")
        self.assertEqual(false_alarm["control"]["state"], "awaiting_buyer")
        self.assertFalse(false_alarm["control"]["hold_active"])

        real_esc = json.loads(self.run_cli("show", "buyer_real_esc").stdout)
        self.assertEqual(len(real_esc["pending_items"]), 1)
        self.assertEqual(real_esc["pending_items"][0]["item_key"], "9002")
        self.assertEqual(real_esc["control"]["state"], "needs_owner")
        self.assertTrue(real_esc["control"]["hold_active"])

    def test_escalation_identity_survives_status_transition(self) -> None:
        record = {"username": "buyer_transition", "escalation_id": "esc-1", "status": "pending"}
        journal = self.write_json("transition.json", {"owner_escalations": [record]})
        self.run_cli("sync", "--journal", str(journal))
        record["status"] = "resolved"
        self.write_json("transition.json", {"owner_escalations": [record]})
        self.run_cli("sync", "--journal", str(journal))
        view = json.loads(self.run_cli("show", "buyer_transition").stdout)
        self.assertEqual(view["pending_items"], [])
        self.assertEqual(len(view["historical_items"]), 1)
        self.assertEqual(len(view["source_records"]), 2)
        self.assertTrue(view["control"]["hold_active"])

    def test_resolved_escalation_reopens_idempotently_with_hold(self) -> None:
        record = {"username": "buyer_reopen", "escalation_id": "esc-1", "status": "resolved"}
        journal = self.write_json("reopen.json", {"owner_escalations": [record]})
        self.run_cli("sync", "--journal", str(journal))
        view = json.loads(self.run_cli("show", "buyer_reopen").stdout)
        self.assertEqual(view["historical_items"][0]["status"], "invalidated")
        self.assertFalse(view["control"]["hold_active"])

        record["status"] = "pending"
        self.write_json("reopen.json", {"owner_escalations": [record]})
        for _ in range(2):
            self.run_cli("sync", "--journal", str(journal))
            view = json.loads(self.run_cli("show", "buyer_reopen").stdout)
            self.assertEqual(len(view["pending_items"]), 1)
            self.assertEqual(view["pending_items"][0]["item_key"], "esc-1")
            self.assertEqual(view["pending_items"][0]["status"], "pending")
            self.assertEqual(view["historical_items"], [])
            self.assertEqual([r["payload"]["status"] for r in view["source_records"]], ["resolved", "pending"])
            self.assertEqual(view["control"]["state"], "needs_owner")
            self.assertTrue(view["control"]["hold_active"])
            self.assertFalse(view["control"]["automation_allowed"])

    def test_unresolved_escalation_stays_pending(self) -> None:
        journal = self.write_json("unresolved.json", {"owner_escalations": [{"username": "buyer_test", "status": "unresolved"}]})
        self.run_cli("sync", "--journal", str(journal))
        view = json.loads(self.run_cli("show", "buyer_test").stdout)
        self.assertTrue(view["control"]["hold_active"])
        self.assertEqual(len(view["pending_items"]), 1)

    def test_generic_nested_records_and_conflicting_identity(self) -> None:
        journal = self.write_json("nested.json", {"archive": {"records": [{"username": "buyer_nested", "city": "Example"}]}})
        self.run_cli("sync", "--journal", str(journal))
        view = json.loads(self.run_cli("show", "buyer_nested").stdout)
        self.assertEqual(view["source_records"][0]["provenance"], "$.archive.records[0]")
        conflict = self.write_json("identity.json", {"archive": {"username": "buyer_one", "detail": {"username": "buyer_two"}}})
        self.assertNotEqual(self.run_cli("sync", "--journal", str(conflict), check=False).returncode, 0)

    def test_fact_contradictions_and_historical_vs_live_truth(self) -> None:
        journal = {
            "leads": [
                {
                    "username": "buyer_conflict",
                    "city": "Mumbai",
                    "quantity": 3,
                    "status": "unconfirmed",
                }
            ],
            "check_2026_12_04_1200_ist": {
                "public_offer_intent": {
                    "username": "buyer_conflict",
                    "city": "Bengaluru",
                    "quantity": 2,
                    "url": "https://www.reddit.com/r/fredagain_india/comments/abc/wtb/",
                }
            },
        }
        jpath = self.write_json("conflict.json", journal)
        self.run_cli("sync", "--journal", str(jpath))

        view = json.loads(self.run_cli("show", "buyer_conflict").stdout)
        qty_vals = {item["value"]: item for item in view["facts"]["quantity"]}
        self.assertEqual(set(qty_vals.keys()), {"3", "2"})
        self.assertEqual(qty_vals["3"]["truth_status"], "historical_imported")
        self.assertEqual(qty_vals["3"]["provenance"], "$.leads[0]")
        self.assertEqual(qty_vals["2"]["provenance"], "$.check_2026_12_04_1200_ist.public_offer_intent")
        conflict_keys = {c["fact_key"] for c in view["fact_contradictions"]}
        self.assertEqual(conflict_keys, {"city", "quantity"})

    def test_control_hold_survives_sync_and_list_reports_actionable_holds(self) -> None:
        journal = {
            "leads": [
                {"username": "buyer_hold", "city": "Mumbai", "status": "initial"},
                {"username": "buyer_clear", "city": "Bengaluru", "status": "initial"},
            ],
            "discovery_pending_clarifications": [
                {"username": "buyer_clear", "target": "t3_x1", "reason": "Date unclear"}
            ],
        }
        jpath = self.write_json("hold1.json", journal)
        self.run_cli("sync", "--journal", str(jpath))
        self.run_cli(
            "control",
            "buyer_hold",
            "--state",
            "human_owned",
            "--reason",
            "Owner arranging f2f location directly",
        )

        journal2 = {
            "handled_messages": [
                {
                    "username": "buyer_hold",
                    "event_id": "$evt_hold_new",
                    "text": "I am near Bandra",
                    "conversation_url": "https://www.reddit.com/chat/room/!roomHold%3Areddit.com",
                }
            ]
        }
        jpath2 = self.write_json("hold2.json", journal2)
        self.run_cli("sync", "--journal", str(jpath2))

        held = json.loads(self.run_cli("show", "buyer_hold").stdout)
        self.assertEqual(held["control"]["state"], "human_owned")
        self.assertEqual(held["control"]["source"], "manual_control")
        self.assertEqual(held["control"]["reason"], "Owner arranging f2f location directly")
        self.assertFalse(held["control"]["automation_allowed"])

        listing = json.loads(self.run_cli("list").stdout)
        self.assertEqual(listing["buyer_count"], 2)
        self.assertEqual(listing["actionable_hold_count"], 1)
        self.assertEqual(listing["actionable_holds"][0]["canonical_username"], "buyer_hold")

    def test_malformed_journal_fails_without_wiping_prior_state(self) -> None:
        valid = {
            "leads": [
                {"username": "buyer_safe", "city": "Mumbai", "status": "initial"}
            ]
        }
        jpath = self.write_json("valid.json", valid)
        self.run_cli("sync", "--journal", str(jpath))

        bad_json = self.root / "truncated.json"
        bad_json.write_text('{"handled_messages": [', encoding="utf-8")
        res1 = self.run_cli("sync", "--journal", str(bad_json), check=False)
        self.assertNotEqual(res1.returncode, 0)

        bad_schema = self.write_json(
            "bad_schema.json",
            {
                "leads": [{"username": "buyer_new", "city": "Bengaluru"}],
                "handled_messages": [{"username": "../etc/passwd", "text": "bad"}],
            },
        )
        res2 = self.run_cli("sync", "--journal", str(bad_schema), check=False)
        self.assertNotEqual(res2.returncode, 0)

        listing = json.loads(self.run_cli("list").stdout)
        self.assertEqual(listing["buyer_count"], 1)
        self.assertEqual(listing["buyers"][0]["canonical_username"], "buyer_safe")
        self.assertEqual(bad_json.read_text(encoding="utf-8"), '{"handled_messages": [')

    def test_url_traversal_rejected_on_all_reddit_routes(self) -> None:
        from buyer_context import BuyerContextError, validate_reddit_url
        for base in ("https://www.reddit.com/r/example/comments/abc/", "https://www.reddit.com/chat/room/", "https://chat.reddit.com/room/"):
            for suffix in ("../../account", "%2e%2e%2faccount", "%252e%252e%252faccount", "room\\..\\account"):
                with self.subTest(url=base + suffix), self.assertRaises(BuyerContextError):
                    validate_reddit_url(base + suffix)
        for url in ("https://chat.reddit.com/room/!opaque%3Areddit.com", "https://www.reddit.com/chat/room/!opaque%3Areddit.com", "https://www.reddit.com/r/example/comments/abc/title/"):
            self.assertEqual(validate_reddit_url(url), url)

    def test_unsafe_usernames_and_disallowed_urls_rejected(self) -> None:
        seed = self.write_json("seed.json", {"leads": [{"username": "buyer_ok"}]})
        self.run_cli("sync", "--journal", str(seed))

        for bad_user in ("", "../etc/passwd", "u/buyer_ok", "buyer; DROP TABLE buyers;--", "ChimeraElixir"):
            res = self.run_cli("show", bad_user, check=False)
            self.assertNotEqual(res.returncode, 0, msg=f"Expected rejection for {bad_user!r}")

        res_ctrl = self.run_cli(
            "control", "buyer_ok", "--state", "needs_owner", "--reason", "   ", check=False
        )
        self.assertNotEqual(res_ctrl.returncode, 0)

        bad_urls = [
            "http://www.reddit.com/r/fredagain_india/comments/abc123/wtb/",
            "https://evil.example.com/pay",
            "upi://pay?pa=seller@upi",
            "https://www.reddit.com/login",
            "https://www.reddit.com/account",
            "https://oauth.reddit.com/api/v1/authorize",
        ]
        for idx, bad_url in enumerate(bad_urls):
            rec = self.write_json(
                f"bad_url_{idx}.json",
                {
                    "username": "buyer_ok",
                    "event_id": f"$evt_bad_url_{idx}",
                    "observed_at": "2026-12-04T10:00:00+05:30",
                    "direction": "incoming",
                    "author": "buyer_ok",
                    "text": "check link",
                    "url": bad_url,
                    "provenance": "test:bad_url",
                },
            )
            res = self.run_cli("record", "--file", str(rec), check=False)
            self.assertNotEqual(res.returncode, 0, msg=f"Expected rejection for {bad_url!r}")

        view = json.loads(self.run_cli("show", "buyer_ok").stdout)
        self.assertEqual(view["events"], [])
        self.assertEqual(view["sources"]["public_targets"], [])

    def test_record_deduplicates_repeat_event_retaining_new_source_links(self) -> None:
        journal = self.write_json("empty.json", {})
        self.run_cli("sync", "--journal", str(journal))
        rec1 = self.write_json(
            "rec1.json",
            {
                "username": "buyer_obs",
                "event_id": "$evt_dup_1",
                "observed_at": "2026-12-04T11:00:00+05:30",
                "direction": "incoming",
                "author": "buyer_obs",
                "text": "Still available?",
                "conversation_url": "https://www.reddit.com/chat/room/!obsRoom%3Areddit.com",
                "provenance": "live_ax:pass1",
            },
        )
        out1 = json.loads(self.run_cli("record", "--file", str(rec1)).stdout)
        self.assertTrue(out1["event_added"])
        self.assertFalse(out1["deduplicated"])

        rec2 = self.write_json(
            "rec2.json",
            {
                "username": "buyer_obs",
                "event_id": "$evt_dup_1",
                "observed_at": "2026-12-04T11:01:00+05:30",
                "direction": "incoming",
                "author": "buyer_obs",
                "text": "Still available?",
                "url": "https://www.reddit.com/r/fredagain_india/comments/post99/wtb/",
                "target_id": "t3_post99",
                "provenance": "live_ax:pass2",
            },
        )
        out2 = json.loads(self.run_cli("record", "--file", str(rec2)).stdout)
        self.assertFalse(out2["event_added"])
        self.assertTrue(out2["deduplicated"])
        self.assertEqual(out2["sources_added"], 1)

        view = json.loads(self.run_cli("show", "buyer_obs").stdout)
        self.assertEqual(len(view["events"]), 1)
        self.assertEqual(len(view["sources"]["dm_rooms"]), 1)
        self.assertEqual(len(view["sources"]["public_targets"]), 1)

    def test_record_conflicting_author_fails_closed_and_requires_coherent_direction(self) -> None:
        journal = self.write_json("empty.json", {})
        self.run_cli("sync", "--journal", str(journal))
        base = self.write_json(
            "base.json",
            {
                "username": "buyer_auth",
                "event_id": "$evt_auth_1",
                "observed_at": "2026-12-04T11:10:00+05:30",
                "direction": "incoming",
                "author": "buyer_auth",
                "text": "Where are you located?",
                "conversation_url": "https://www.reddit.com/chat/room/!authRoom%3Areddit.com",
                "provenance": "live_ax:1",
            },
        )
        self.run_cli("record", "--file", str(base))

        # Incoherent incoming author
        bad_in = self.write_json(
            "bad_in.json",
            {
                "username": "buyer_auth",
                "event_id": "$evt_auth_2",
                "observed_at": "2026-12-04T11:11:00+05:30",
                "direction": "incoming",
                "author": "ChimeraElixir",
                "text": "oops",
                "provenance": "live_ax:2",
            },
        )
        self.assertNotEqual(self.run_cli("record", "--file", str(bad_in), check=False).returncode, 0)

        # Incoherent outgoing author
        bad_out = self.write_json(
            "bad_out.json",
            {
                "username": "buyer_auth",
                "event_id": "$evt_auth_3",
                "observed_at": "2026-12-04T11:12:00+05:30",
                "direction": "outgoing",
                "author": "buyer_auth",
                "text": "oops",
                "provenance": "live_ax:3",
            },
        )
        self.assertNotEqual(self.run_cli("record", "--file", str(bad_out), check=False).returncode, 0)

        # Conflicting same-message author/direction on existing event_id must fail closed
        conflict = self.write_json(
            "conflict_evt.json",
            {
                "username": "buyer_auth",
                "event_id": "$evt_auth_1",
                "observed_at": "2026-12-04T11:13:00+05:30",
                "direction": "outgoing",
                "author": "ChimeraElixir",
                "text": "Where are you located?",
                "url": "https://www.reddit.com/r/fredagain_india/comments/should_rollback/wtb/",
                "provenance": "live_ax:4",
            },
        )
        self.assertNotEqual(self.run_cli("record", "--file", str(conflict), check=False).returncode, 0)

        view = json.loads(self.run_cli("show", "buyer_auth").stdout)
        self.assertEqual(len(view["events"]), 1)
        self.assertEqual(view["events"][0]["author"], "buyer_auth")
        self.assertEqual(view["events"][0]["direction"], "incoming")
        self.assertEqual(view["sources"]["public_targets"], [])

    def test_import_conflicting_metadata_is_not_attributed(self) -> None:
        journal = self.write_json("metadata.json", {
            "handled_messages": [{"username": "buyer_meta", "event_id": "$bad_in", "direction": "outgoing", "author": "ChimeraElixir"}],
            "public_response_intents": [{"username": "buyer_meta", "reply_id": "$bad_reply", "verified_author": "other_user"},
                                        {"username": "buyer_meta", "outgoing_event_id": "$seller", "verified_author": "ChimeraElixir"}]
        })
        self.run_cli("sync", "--journal", str(journal))
        view = json.loads(self.run_cli("show", "buyer_meta").stdout)
        self.assertEqual([(e["event_id"], e["author_origin"]) for e in view["events"]], [("$seller", "seller_unspecified")])
        self.assertEqual(len(view["source_records"]), 3)

    def test_import_does_not_guess_message_sender_or_seller_operator(self) -> None:
        journal = self.write_json("labels.json", {
            "handled_messages": [{
                "username": "buyer_labels",
                "live_message_records": [
                    {"event_id": "$seller_label", "label": "ChimeraElixir said", "text": "Hi"},
                    {"event_id": "$buyer_label", "label": "buyer_labels said", "text": "Hello"},
                    {"event_id": "$unknown_label", "label": "", "text": "Unknown"},
                    {"event_id": "$other_label", "label": "someone_else said", "text": "Other"}
                ]
            }]
        })
        self.run_cli("sync", "--journal", str(journal))
        view = json.loads(self.run_cli("show", "buyer_labels").stdout)
        events = {event["event_id"]: event for event in view["events"]}
        self.assertEqual(set(events), {"$seller_label", "$buyer_label"})
        self.assertEqual(events["$seller_label"]["author_origin"], "seller_unspecified")
        self.assertEqual(events["$buyer_label"]["author"], "buyer_labels")
        self.assertEqual(len(view["source_records"][0]["payload"]["live_message_records"]), 4)

    def test_record_distinguishes_manual_vs_agent_outgoing_without_guessing_from_text(self) -> None:
        journal = self.write_json("empty.json", {})
        self.run_cli("sync", "--journal", str(journal))
        agent_rec = self.write_json(
            "out_agent.json",
            {
                "username": "buyer_origin",
                "event_id": "$evt_out_agent",
                "observed_at": "2026-12-04T12:00:00+05:30",
                "direction": "outgoing",
                "author": "ChimeraElixir",
                "author_origin": "seller_agent",
                "text": "Hey man that was my agent, where are you located?",
                "provenance": "live_ax:agent",
            },
        )
        manual_rec = self.write_json(
            "out_manual.json",
            {
                "username": "buyer_origin",
                "event_id": "$evt_out_manual",
                "observed_at": "2026-12-04T12:05:00+05:30",
                "direction": "outgoing",
                "author": "ChimeraElixir",
                "author_origin": "seller_manual",
                "text": "Sure, let me check.",
                "provenance": "live_ax:manual",
            },
        )
        unspec_rec = self.write_json(
            "out_unspec.json",
            {
                "username": "buyer_origin",
                "event_id": "$evt_out_unspec",
                "observed_at": "2026-12-04T12:06:00+05:30",
                "direction": "outgoing",
                "author": "ChimeraElixir",
                "text": "Hey man that was my agent",
                "provenance": "live_ax:unspec",
            },
        )
        self.run_cli("record", "--file", str(agent_rec))
        self.run_cli("record", "--file", str(manual_rec))
        self.run_cli("record", "--file", str(unspec_rec))

        view = json.loads(self.run_cli("show", "buyer_origin").stdout)
        by_id = {e["event_id"]: e for e in view["events"]}
        self.assertEqual(by_id["$evt_out_agent"]["author_origin"], "seller_agent")
        self.assertEqual(by_id["$evt_out_manual"]["author_origin"], "seller_manual")
        self.assertEqual(by_id["$evt_out_unspec"]["author_origin"], "seller_unspecified")

    def _clarification_journal(self, **extra: object) -> Path:
        entry = {"username": "buyer_clar", "target": "t1_abc", "reason": "Date unclear", **extra}
        return self.write_json("clar.json", {"discovery_pending_clarifications": [entry]})

    def _clar_rows(self) -> list[tuple[str, str]]:
        con = sqlite3.connect(self.db_path)
        try:
            return con.execute(
                "SELECT item_key, status FROM pending_items WHERE item_kind='clarification' ORDER BY item_key"
            ).fetchall()
        finally:
            con.close()

    def test_unresolved_clarification_pending_with_stable_key(self) -> None:
        journal = self._clarification_journal()
        for _ in range(2):
            self.run_cli("sync", "--journal", str(journal))
            self.assertEqual(self._clar_rows(), [("t1_abc", "pending")])

    def test_resolved_clarification_edit_invalidates_same_row(self) -> None:
        journal = self._clarification_journal()
        self.run_cli("sync", "--journal", str(journal))
        self._clarification_journal(status="resolved")
        for _ in range(2):
            self.run_cli("sync", "--journal", str(journal))
            self.assertEqual(self._clar_rows(), [("t1_abc", "invalidated")])
        view = json.loads(self.run_cli("show", "buyer_clar").stdout)
        self.assertEqual(view["pending_items"], [])

    def test_legacy_hashed_clarification_row_converges_on_sync(self) -> None:
        journal = self._clarification_journal(status="resolved")
        self.run_cli("sync", "--journal", str(journal))
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT INTO pending_items (buyer_id, item_kind, item_key, status, summary, provenance, raw_json)"
            " SELECT id, 'clarification', 't1_abc:f6c5a632cc59', 'pending', 'old', 'p', '{}' FROM buyers"
            " WHERE canonical_username='buyer_clar'"
        )
        con.execute(  # LIKE-wildcard lookalike must not be touched
            "INSERT INTO pending_items (buyer_id, item_kind, item_key, status, summary, provenance, raw_json)"
            " SELECT id, 'clarification', 'tXX_abc:aaaaaaaaaaaa', 'pending', 'other', 'p', '{}' FROM buyers"
            " WHERE canonical_username='buyer_clar'"
        )
        con.commit()
        con.close()
        self.run_cli("sync", "--journal", str(journal))
        self.assertEqual(
            self._clar_rows(),
            [("t1_abc", "invalidated"), ("t1_abc:f6c5a632cc59", "invalidated"), ("tXX_abc:aaaaaaaaaaaa", "pending")],
        )

    def test_escalation_pending_behavior_unchanged_alongside_clarification(self) -> None:
        journal = self.write_json(
            "mix.json",
            {
                "discovery_pending_clarifications": [{"username": "buyer_mix", "target": "t1_m", "reason": "r", "status": "resolved"}],
                "owner_escalations": [{"username": "buyer_mix", "escalation_id": "esc-9", "status": "pending"}],
            },
        )
        self.run_cli("sync", "--journal", str(journal))
        view = json.loads(self.run_cli("show", "buyer_mix").stdout)
        self.assertEqual([(i["item_kind"], i["item_key"]) for i in view["pending_items"]], [("owner_escalation", "esc-9")])


if __name__ == "__main__":
    unittest.main()
