"""Synthetic unit tests; no browser, real database, or live config is used."""
import fcntl
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cheap_watcher


class CheapWatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config_path = self.root / 'config.json'
        self.config = {key: str(self.root / key) for key in ('preflight_script', 'collector_script', 'collector_config', 'gate_script', 'observation', 'state', 'health')}
        self.config_path.write_text(json.dumps(self.config))
        Path(self.config['collector_script']).write_text('# synthetic script')
        self.obs = {'status': 'ok', 'account': 'ChimeraElixir', 'request_count': 0, 'request_list_verified': True, 'inbox_verified': True, 'monitored_usernames': ['Buyer_1'], 'conversations': []}
        self.calls = []

    def fake(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if len(cmd) > 1 and cmd[0] == cheap_watcher.sys.executable and cmd[1] == self.config['collector_script']:
            Path(self.config['observation']).write_text(json.dumps(self.obs))
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'status': self.obs['status']}), '')
        if cmd[1] == self.config['preflight_script']:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'status': 'TIXSELLER_CONTEXT_READY', 'database': '/synthetic/db', 'buyers_total': 0, 'sources_total': 0, 'records_total': 0, 'events_total': 0, 'pending_items_total': 0, 'skipped_without_username': 0, 'actionable_holds': []}), '')
        # Exercise the real gate, not a synthetic gate result.
        cmd[1] = str(Path(__file__).with_name('inbox_gate.py'))
        return subprocess.run(cmd, **kwargs)

    def run_check(self, ack=None):
        with patch('cheap_watcher.subprocess.run', side_effect=self.fake), patch('cheap_watcher.time.time', return_value=360000):
            return cheap_watcher.check(self.config_path, ack)

    def test_poll_ack_unchanged_and_collector_blocked(self):
        # Capture the unpatched subprocess implementation for the gate call.
        real_run = subprocess.run
        def fake(cmd, **kwargs):
            if len(cmd) > 1 and cmd[1] == self.config['gate_script']:
                self.calls.append((cmd[:], kwargs))
                cmd[1] = str(Path(__file__).with_name('inbox_gate.py'))
                return real_run(cmd, **kwargs)
            return self.fake(cmd, **kwargs)
        with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
            first, rc = cheap_watcher.check(self.config_path, None)
            self.assertEqual(rc, 0)
            collector_call = next(cmd for cmd, _ in self.calls if len(cmd) > 1 and cmd[1] == self.config['collector_script'])
            self.assertEqual(collector_call, [cheap_watcher.sys.executable, self.config['collector_script'], '--config', self.config['collector_config']])
            self.assertTrue(first['wakeAgent'])
            token = first['pending_fingerprint']
            ack, rc = cheap_watcher.check(self.config_path, token)
            self.assertEqual(rc, 0)
            self.assertEqual(self.calls[-1][0][-2:], ['--ack', token])
            unchanged, rc = cheap_watcher.check(self.config_path, None)
            self.assertFalse(unchanged['wakeAgent'])
            self.assertEqual(unchanged['status'], 'TIXSELLER_CONTEXT_READY')
            with patch('cheap_watcher.time.time', return_value=363600):
                periodic, rc = cheap_watcher.check(self.config_path, None)
            self.assertTrue(periodic['wakeAgent'])
            self.assertEqual(periodic['scan_kind'], 'hourly_full_scan_due')
            stale, rc = cheap_watcher.check(self.config_path, token)
            self.assertEqual(rc, 1)
            self.assertEqual(stale['status'], 'TIXSELLER_CONTEXT_BLOCKED')
            self.assertTrue(cheap_watcher.check(self.config_path, None)[0]['wakeAgent'])
            before = Path(self.config['state']).read_bytes()
            self.obs['status'] = 'blocked'
            blocked, rc = cheap_watcher.check(self.config_path, None)
            self.assertEqual(rc, 0)
            self.assertEqual(blocked['status'], 'TIXSELLER_CONTEXT_BLOCKED')
            self.assertFalse(blocked['wakeAgent'])
            self.assertEqual(before, Path(self.config['state']).read_bytes())
            self.assertEqual(json.loads(Path(self.config['health']).read_text())['status'], blocked['status'])

    def test_collector_timeout_blocks_without_changing_gate_state(self):
        def timeout(cmd, **kwargs):
            if cmd[1] == self.config['collector_script']:
                raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])
            return self.fake(cmd, **kwargs)
        with patch('cheap_watcher.subprocess.run', side_effect=timeout):
            result, rc = cheap_watcher.check(self.config_path, None)
        self.assertEqual(result['status'], 'TIXSELLER_CONTEXT_BLOCKED')
        self.assertEqual(result['error_stage'], 'collector')
        self.assertEqual(result['error_type'], 'TimeoutExpired')
        self.assertFalse(result['wakeAgent'])
        self.assertEqual(json.loads(Path(self.config['health']).read_text())['error_stage'], 'collector')
        self.assertFalse(Path(self.config['state']).exists())

    def test_preflight_failure_stops_collection(self):
        with patch('cheap_watcher.subprocess.run', return_value=subprocess.CompletedProcess([], 1, '{}', '')) as run:
            result, rc = cheap_watcher.check(self.config_path, None)
        self.assertEqual(rc, 0)
        self.assertEqual(result['status'], 'TIXSELLER_CONTEXT_BLOCKED')
        self.assertEqual(run.call_count, 1)

    def v1_heal_fake(self, status='ok', collector=None, reason=None):
        Path(self.config['collector_config']).write_text(json.dumps(collector or {'session': 'tixseller-cheap', 'target_id': 'TAB'}))
        real_run = subprocess.run
        def fake(cmd, **kwargs):
            if cmd[1].endswith('browser_heal.py'):
                self.calls.append((cmd, kwargs))
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'status': status, **({'reason': reason} if reason else {})}), '')
            if cmd[1] == self.config['gate_script']:  # the real gate, as in the other tests
                self.calls.append((cmd[:], kwargs))
                cmd[1] = str(Path(__file__).with_name('inbox_gate.py'))
                return real_run(cmd, **kwargs)
            return self.fake(cmd, **kwargs)
        return fake

    def test_v1_heal_runs_before_collector(self):
        with patch('cheap_watcher.subprocess.run', side_effect=self.v1_heal_fake()), patch('cheap_watcher.time.time', return_value=360000):
            out, rc = cheap_watcher.check(self.config_path, None)
        self.assertEqual((out['status'], out.get('error_stage'), out.get('error_type')), ('TIXSELLER_CONTEXT_READY', None, None))
        order = [cmd[1] for cmd, _ in self.calls]
        heal = str(Path(cheap_watcher.__file__).with_name('browser_heal.py'))
        self.assertEqual(order[:3], [self.config['preflight_script'], heal, self.config['collector_script']])
        self.assertEqual((self.calls[1][0][2:], self.calls[1][1]['timeout']), (['--config', self.config['collector_config']], 90))

    def test_v1_blocked_heal_blocks_at_browser_stage(self):
        with patch('cheap_watcher.subprocess.run', side_effect=self.v1_heal_fake('blocked')):
            out, rc = cheap_watcher.check(self.config_path, None)
        self.assertEqual((out['status'], out['error_stage'], out['wakeAgent']), ('TIXSELLER_CONTEXT_BLOCKED', 'browser', False))
        self.assertNotIn(self.config['collector_script'], [cmd[1] for cmd, _ in self.calls])

    def test_heal_reason_reaches_the_blocked_output(self):
        # the owner must see "tab_hidden" (un-minimise Chrome), not just "browser"
        for reason, expect in (('tab_hidden', 'tab_hidden'), ('Some Page Text!', 'unknown')):
            with self.subTest(reason=reason), patch('cheap_watcher.subprocess.run', side_effect=self.v1_heal_fake('blocked', reason=reason)):
                out, rc = cheap_watcher.check(self.config_path, None)
                self.assertEqual((out['error_stage'], out.get('error_reason')), ('browser', expect))

    def test_v1_collector_config_without_target_skips_heal(self):
        for collector in ({'session': 'tixseller-cheap'}, {'target_id': ''}, {'target_id': 5}):
            with self.subTest(collector=collector):
                self.calls.clear()
                with patch('cheap_watcher.subprocess.run', side_effect=self.v1_heal_fake(collector=collector)), patch('cheap_watcher.time.time', return_value=360000):
                    cheap_watcher.check(self.config_path, None)
                self.assertFalse([c for c, _ in self.calls if c[1].endswith('browser_heal.py')])
                self.assertIn(self.config['collector_script'], [cmd[1] for cmd, _ in self.calls])


class CheapWatcherV2Test(unittest.TestCase):
    def fixture(self, root):
        from buyer_context import open_db
        db = root / 'buyers.db'
        with open_db(db, allow_create=True):
            pass
        config = {k: str(root / k) for k in cheap_watcher.KEYS}
        config.update(schema_version=2, expected_account='TestAccount')
        path = root / 'config.json'
        path.write_text(json.dumps(config))
        collector = {'expected_account': 'TestAccount', 'database': str(db), 'output': config['observation']}
        Path(config['collector_config']).write_text(json.dumps(collector))
        return path, config, collector, db

    def poll_fixture(self, root, seed=True):
        from buyer_context import cmd_sync
        from inbox_gate import SOURCES
        path, config, collector, db = self.fixture(root)
        if seed:
            journal = root / 'journal.json'
            journal.write_text(json.dumps({'leads': [{'username': 'Buyer_1', 'status': 'initial'}]}))
            cmd_sync(db, journal)
        obs = {'schema_version': 2, 'status': 'ok', 'account': 'TestAccount', 'run_id': 'run', 'observed_at': 'now', 'monitored_usernames': ['Buyer_1'], 'conversations': [{'username': 'BUYER_1', 'signature': 'sig1', 'ticket_related': True, 'automation_allowed': True, 'control_state': 'bot_active'}], 'request_count': 0, 'request_signature': 'empty', 'pending_targets': [], 'coverage': {s: {'status': 'checked', 'complete': True, 'context': s} for s in SOURCES}, 'source_items': {s: [] for s in SOURCES}}
        real_run = subprocess.run
        calls = []
        def fake(cmd, **kwargs):
            calls.append(cmd[1])
            if cmd[1] == config['preflight_script']:
                data = {'status': 'TIXSELLER_CONTEXT_READY', 'database': str(db), 'actionable_holds': [], **{k: 0 for k in cheap_watcher.COUNTS}}
            elif cmd[1] == config['collector_script']:
                tmp = root / 'new-observation'
                tmp.write_text(json.dumps(obs))
                tmp.replace(config['observation'])
                data = {'status': 'ok'}
            else:
                cmd[1] = str(Path(__file__).with_name('inbox_gate.py'))
                return real_run(cmd, **kwargs)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(data), '')
        return path, config, db, obs, calls, fake

    def test_explicit_migration_preserves_legacy_hold_and_chains_ack(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, calls, fake = self.poll_fixture(root)
            config['expected_account'] = obs['account'] = 'ChimeraElixir'
            path.write_text(json.dumps(config))
            collector = json.loads(Path(config['collector_config']).read_text())
            collector['expected_account'] = 'ChimeraElixir'
            Path(config['collector_config']).write_text(json.dumps(collector))
            legacy = {'status': 'ok', 'account': 'ChimeraElixir', 'request_count': 0,
                      'request_list_verified': True, 'inbox_verified': True,
                      'monitored_usernames': ['Held_1'], 'conversations': [
                          {'username': 'Held_1', 'signature': 'legacy', 'ticket_related': True,
                           'automation_allowed': False}]}
            legacy_path = root / 'legacy.json'
            legacy_path.write_text(json.dumps(legacy))
            gate = Path(__file__).with_name('inbox_gate.py')
            proc = subprocess.run([cheap_watcher.sys.executable, str(gate), '--state', config['state'],
                                   '--observation', str(legacy_path)], capture_output=True, text=True, check=True)
            old_token = json.loads(proc.stdout)['pending_fingerprint']
            before = Path(config['state']).read_bytes()
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                blocked, _ = cheap_watcher.check(path, None)
                self.assertEqual(blocked['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                self.assertEqual(Path(config['state']).read_bytes(), before)
                migrated, _ = cheap_watcher.check(path, None, migrate=True)
                self.assertEqual(migrated['status'], 'TIXSELLER_CONTEXT_READY')
                new_token = migrated['pending_fingerprint']
                self.assertNotEqual(old_token, new_token)
                row = json.loads(Path(config['state']).read_text())['conversations']['held_1']
                self.assertEqual((row['legacy_v1'], row['automation_allowed']), (True, False))
                self.assertEqual(cheap_watcher.check(path, old_token)[0]['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                self.assertEqual(cheap_watcher.check(path, new_token)[0]['reasons'], ['acknowledged'])

    def test_v2_hourly_classification_and_stable_metadata(self):
        with tempfile.TemporaryDirectory() as d:
            path, config, db, obs, calls, fake = self.poll_fixture(Path(d))
            obs['pending_targets'] = ['synthetic-target']
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                first, _ = cheap_watcher.check(path, None, bootstrap=True)
                self.assertEqual(first['scan_kind'], 'hourly_full_scan_due')
                cheap_watcher.check(path, first['pending_fingerprint'])
                obs['pending_targets'] = []
                obs.update(run_id='another-run', observed_at='later')
                same, _ = cheap_watcher.check(path, None)
                self.assertIs(same['wakeAgent'], False)
                self.assertEqual(same['scan_kind'], 'incremental')
                with patch('cheap_watcher.time.time', return_value=363600):
                    hourly, _ = cheap_watcher.check(path, None)
                    self.assertIs(hourly['wakeAgent'], True)
                    self.assertEqual(hourly['scan_kind'], 'hourly_full_scan_due')
                    cheap_watcher.check(path, hourly['pending_fingerprint'])
                    obs['source_items']['notifications'] = [{'native_id': 'synthetic-a', 'signature': 'same'}]
                    changed, _ = cheap_watcher.check(path, None)
                    cheap_watcher.check(path, changed['pending_fingerprint'])
                    obs['source_items']['notifications'][0]['native_id'] = 'synthetic-b'
                    changed_again, _ = cheap_watcher.check(path, None)
                    self.assertIs(changed_again['wakeAgent'], True)
                    self.assertEqual(changed_again['scan_kind'], 'incremental')
                state = json.loads(Path(config['state']).read_text())
                self.assertEqual(state['pending_targets'], ['synthetic-target'])

    def test_v2_ready_health_provenance_is_safe_and_ack_has_no_source(self):
        with tempfile.TemporaryDirectory() as d:
            path, config, db, obs, calls, fake = self.poll_fixture(Path(d))
            obs['run_id'] = 'synthetic-run-42'
            obs['coverage']['known_dms']['extra'] = 'synthetic-message-body-secret'
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                out, _ = cheap_watcher.check(path, None, bootstrap=True)
                self.assertEqual(out['schema_version'], 2)
                self.assertEqual(out['run_id'], 'synthetic-run-42')
                self.assertEqual(out['coverage']['known_dms'], {'status': 'checked', 'complete': True, 'context': 'known_dms'})
                self.assertNotIn('synthetic-message-body-secret', json.dumps(out))
                self.assertEqual(json.loads(Path(config['health']).read_text()), out)
                ack, _ = cheap_watcher.check(path, out['pending_fingerprint'])
                self.assertNotIn('run_id', ack)
                self.assertNotIn('coverage', ack)

    def test_real_cli_migration_and_invalid_modes_preserve_state(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, _, _ = self.poll_fixture(root)
            config['expected_account'] = obs['account'] = 'ChimeraElixir'
            config['gate_script'] = str(Path(__file__).with_name('inbox_gate.py'))
            path.write_text(json.dumps(config))
            collector = json.loads(Path(config['collector_config']).read_text())
            collector['expected_account'] = 'ChimeraElixir'
            Path(config['collector_config']).write_text(json.dumps(collector))
            pre = {'status': 'TIXSELLER_CONTEXT_READY', 'database': str(db), 'actionable_holds': [],
                   **{k: 0 for k in cheap_watcher.COUNTS}}
            Path(config['preflight_script']).write_text('import json\nprint(' + repr(json.dumps(pre)) + ')\n')
            Path(config['collector_script']).write_text(
                'from pathlib import Path\nimport os\n'
                + 'p = Path(' + repr(config['observation']) + ')\n'
                + 'q = p.with_suffix(".synthetic")\nq.write_text(' + repr(json.dumps(obs)) + ')\nos.replace(q, p)\n'
                + 'print(\'{"status":"ok"}\')\n')
            gate = config['gate_script']
            legacy_path = root / 'legacy.json'
            legacy_path.write_text(json.dumps({'status': 'ok', 'account': 'ChimeraElixir',
                'request_count': 0, 'request_list_verified': True, 'inbox_verified': True,
                'monitored_usernames': ['Held_1'], 'conversations': [{'username': 'Held_1',
                'signature': 'legacy', 'ticket_related': True, 'automation_allowed': False}]}))
            subprocess.run([cheap_watcher.sys.executable, gate, '--state', config['state'], '--observation', str(legacy_path)],
                           capture_output=True, text=True, check=True)
            cmd = [cheap_watcher.sys.executable, str(Path(cheap_watcher.__file__)), '--config', str(path)]
            before = Path(config['state']).read_bytes()
            blocked = subprocess.run(cmd, capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(blocked.stdout)['status'], 'TIXSELLER_CONTEXT_BLOCKED')
            self.assertEqual(Path(config['state']).read_bytes(), before)
            migrated = subprocess.run(cmd + ['--migrate'], capture_output=True, text=True, check=True)
            result = json.loads(migrated.stdout)
            self.assertEqual(result['status'], 'TIXSELLER_CONTEXT_READY')
            self.assertEqual(result['scan_kind'], 'hourly_full_scan_due')
            before = Path(config['state']).read_bytes()
            for flags in (['--migrate'], ['--bootstrap'], ['--migrate', '--ack', result['pending_fingerprint']],
                          ['--bootstrap', '--migrate']):
                proc = subprocess.run(cmd + flags, capture_output=True, text=True)
                if flags == ['--bootstrap', '--migrate']:
                    self.assertNotEqual(proc.returncode, 0)
                else:
                    self.assertEqual(json.loads(proc.stdout)['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                self.assertEqual(Path(config['state']).read_bytes(), before)

    def test_migration_api_rejects_invalid_flag_combinations(self):
        for legacy, bootstrap, ack in ((True, False, None), (False, True, None), (False, False, 'a' * 64)):
            with self.subTest(legacy=legacy, bootstrap=bootstrap, ack=ack), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                path, config, _, _ = self.fixture(root)
                if legacy:
                    del config['schema_version']
                    path.write_text(json.dumps(config))
                before = {p.name: p.read_bytes() for p in root.iterdir()}
                with patch('cheap_watcher.subprocess.run') as run:
                    out, _ = cheap_watcher.check(path, ack, bootstrap, migrate=True)
                self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                self.assertEqual(out['error_stage'], 'config')
                run.assert_not_called()
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)

    def test_migrate_missing_corrupt_or_wrong_account_blocks(self):
        for kind in ('missing', 'missing_without_flag', 'corrupt', 'wrong_account'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                path, config, db, obs, calls, fake = self.poll_fixture(root)
                state = Path(config['state'])
                if kind == 'corrupt':
                    state.write_text('{corrupt')
                if kind == 'wrong_account':
                    legacy = root / 'legacy.json'
                    legacy.write_text(json.dumps({'status': 'ok', 'account': 'ChimeraElixir', 'request_count': 0,
                        'request_list_verified': True, 'inbox_verified': True, 'monitored_usernames': ['Held_1'],
                        'conversations': []}))
                    subprocess.run([cheap_watcher.sys.executable, str(Path(__file__).with_name('inbox_gate.py')),
                                    '--state', str(state), '--observation', str(legacy)], capture_output=True, text=True, check=True)
                before = state.read_bytes() if state.exists() else None
                with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                    out, _ = cheap_watcher.check(path, None, migrate=kind != 'missing_without_flag')
                self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                self.assertEqual(state.read_bytes() if state.exists() else None, before)

    def test_fresh_store_hold_overrides_stale_active(self):
        from buyer_context import cmd_control
        for state in ('needs_owner', 'human_owned', 'closed'):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as d:
                path, config, db, obs, calls, fake = self.poll_fixture(Path(d))
                cmd_control(db, 'Buyer_1', state, 'synthetic owner hold')
                before = db.read_bytes()
                with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                    out, _ = cheap_watcher.check(path, None, bootstrap=True)
                self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_READY')
                row = json.loads(Path(config['state']).read_text())['conversations']['buyer_1']
                self.assertEqual((row['control_state'], row['automation_allowed']), (state, False))
                self.assertEqual(db.read_bytes(), before)

    def test_hold_and_explicit_release_require_fresh_active_observation(self):
        from buyer_context import cmd_control
        with tempfile.TemporaryDirectory() as d:
            path, config, db, obs, calls, fake = self.poll_fixture(Path(d))
            cmd_control(db, 'Buyer_1', 'human_owned', 'synthetic hold')
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                def poll(bootstrap=False):
                    before = db.read_bytes()
                    out, _ = cheap_watcher.check(path, None, bootstrap=bootstrap)
                    self.assertEqual(db.read_bytes(), before)
                    self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_READY')
                    return out
                first = poll(True)
                cheap_watcher.check(path, first['pending_fingerprint'])
                obs['conversations'][0]['signature'] = 'incoming-new'
                held = poll()
                row = json.loads(Path(config['state']).read_text())['conversations']['buyer_1']
                self.assertEqual((row['control_state'], row['automation_allowed']), ('human_owned', False))
                self.assertTrue(held['wakeAgent'])  # Incoming work may wake; the buyer remains held.
                ack, _ = cheap_watcher.check(path, held['pending_fingerprint'])
                self.assertEqual(ack['reasons'], ['acknowledged'])
                cmd_control(db, 'Buyer_1', 'bot_active', 'synthetic explicit release')
                obs['conversations'][0].update(control_state='human_owned', automation_allowed=False)
                self.assertFalse(poll()['wakeAgent'])
                row = json.loads(Path(config['state']).read_text())['conversations']['buyer_1']
                self.assertEqual((row['control_state'], row['automation_allowed']), ('human_owned', False))
                obs['conversations'][0].update(control_state='bot_active', automation_allowed=True)
                released = poll()
                self.assertTrue(released['wakeAgent'])
                self.assertNotEqual(released['pending_fingerprint'], first['pending_fingerprint'])
                row = json.loads(Path(config['state']).read_text())['conversations']['buyer_1']
                self.assertEqual((row['control_state'], row['automation_allowed']), ('bot_active', True))

    def test_ambiguous_display_cannot_hide_hold_or_invalid_state(self):
        import sqlite3
        from buyer_context import cmd_control, cmd_sync
        for first_state in ('human_owned', 'invalid'):
            with self.subTest(first_state=first_state), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                path, config, db, obs, calls, fake = self.poll_fixture(root)
                with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                    initial, _ = cheap_watcher.check(path, None, bootstrap=True)
                self.assertEqual(initial['status'], 'TIXSELLER_CONTEXT_READY')
                pending = Path(config['state'])
                pending_before = pending.read_bytes()
                calls.clear()
                journal = root / 'other.json'
                journal.write_text(json.dumps({'leads': [{'username': 'Other_2', 'status': 'initial'}]}))
                cmd_sync(db, journal)
                cmd_control(db, 'Buyer_1', 'human_owned', 'synthetic hold')
                with sqlite3.connect(db) as con:
                    con.execute("UPDATE buyers SET display_username='buyer_1', control_state='bot_active' WHERE canonical_username='other_2'")
                    if first_state == 'invalid':
                        con.execute("UPDATE buyers SET control_state='invalid' WHERE canonical_username='buyer_1'")
                before = db.read_bytes()
                with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                    out, _ = cheap_watcher.check(path, None)
                self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                self.assertNotIn(config['gate_script'], calls)
                self.assertEqual(pending.read_bytes(), pending_before)
                self.assertEqual(db.read_bytes(), before)

    def test_null_display_in_complete_schema_blocks_without_exception(self):
        import sqlite3
        import inbox_collect
        with tempfile.TemporaryDirectory() as d:
            path, config, db, obs, calls, fake = self.poll_fixture(Path(d))
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                initial, _ = cheap_watcher.check(path, None, bootstrap=True)
            self.assertEqual(initial['status'], 'TIXSELLER_CONTEXT_READY')
            pending = Path(config['state']).read_bytes()
            calls.clear()
            with sqlite3.connect(db) as con:
                con.execute('CREATE TABLE replacement AS SELECT * FROM buyers')
                con.execute('DROP TABLE buyers')
                con.execute('ALTER TABLE replacement RENAME TO buyers')
                con.execute('UPDATE buyers SET display_username=NULL')
            before = db.read_bytes()
            with self.assertRaisesRegex(ValueError, 'invalid_buyer_state'):
                inbox_collect._database_users(db)
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                out, _ = cheap_watcher.check(path, None)
            self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
            self.assertNotIn(config['gate_script'], calls)
            self.assertEqual(Path(config['state']).read_bytes(), pending)
            self.assertEqual(db.read_bytes(), before)

    def test_missing_required_column_blocks_without_advancing_pending(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            path, config, db, obs, calls, fake = self.poll_fixture(Path(d))
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                initial, _ = cheap_watcher.check(path, None, bootstrap=True)
            self.assertEqual(initial['status'], 'TIXSELLER_CONTEXT_READY')
            pending = Path(config['state']).read_bytes()
            calls.clear()
            with sqlite3.connect(db) as con:
                con.execute('DROP TABLE facts')
                con.execute('CREATE TABLE facts (x)')
            before = db.read_bytes()
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                out, _ = cheap_watcher.check(path, None)
            self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
            self.assertNotIn(config['gate_script'], calls)
            self.assertEqual(Path(config['state']).read_bytes(), pending)
            self.assertEqual(db.read_bytes(), before)

    def test_invalid_fresh_database_blocks_without_advancing_pending(self):
        import sqlite3
        for kind in ('deleted_after_preflight', 'corrupt', 'missing_table', 'invalid_state', 'unknown_buyer'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as d:
                path, config, db, obs, calls, fake = self.poll_fixture(Path(d))
                with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                    initial, _ = cheap_watcher.check(path, None, bootstrap=True)
                    self.assertTrue(initial['wakeAgent'])
                state = Path(config['state']).read_bytes()
                if kind == 'corrupt':
                    db.write_bytes(b'not a sqlite database')
                elif kind in ('missing_table', 'invalid_state'):
                    with sqlite3.connect(db) as con:
                        if kind == 'missing_table':
                            con.execute('DROP TABLE facts')
                        else:
                            con.execute('PRAGMA ignore_check_constraints = ON')
                            con.execute("UPDATE buyers SET control_state = 'invalid'")
                elif kind == 'unknown_buyer':
                    obs['monitored_usernames'] = ['Unknown_1']
                    obs['conversations'][0]['username'] = 'Unknown_1'
                before = db.read_bytes()
                calls.clear()
                def collect_and_delete(cmd, **kwargs):
                    result = fake(cmd, **kwargs)
                    if kind == 'deleted_after_preflight' and cmd[1] == config['collector_script']:
                        db.unlink()
                    return result
                with patch('cheap_watcher.subprocess.run', side_effect=collect_and_delete), patch('cheap_watcher.time.time', return_value=360000):
                    out, _ = cheap_watcher.check(path, None)
                self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                self.assertIs(out['wakeAgent'], False)
                self.assertEqual(out['error_stage'], 'collector')
                self.assertNotIn(config['gate_script'], calls)
                self.assertEqual(Path(config['state']).read_bytes(), state)
                if kind == 'deleted_after_preflight':
                    self.assertFalse(db.exists())
                else:
                    self.assertEqual(db.read_bytes(), before)

    def test_malformed_config_inputs_fail_closed_without_writes(self):
        for kind in ('config_loop', 'state_loop', 'deep_json'):
            for ack in (None, 'a' * 64):
                with self.subTest(kind=kind, ack=ack is not None), tempfile.TemporaryDirectory() as d:
                    root = Path(d)
                    path = root / 'config.json'
                    config = {k: str(root / k) for k in cheap_watcher.KEYS}
                    loop = root / 'loop'
                    if kind != 'deep_json':
                        loop.symlink_to(loop)
                    if kind == 'state_loop':
                        config['state'] = str(loop)
                    path.write_text('[' * 10000 + ']' * 10000 if kind == 'deep_json' else json.dumps(config))
                    target = loop if kind == 'config_loop' else path
                    before = {p.name: (p.readlink() if p.is_symlink() else p.read_bytes()) for p in root.iterdir()}
                    cmd = [cheap_watcher.sys.executable, str(Path(cheap_watcher.__file__)), '--config', str(target)]
                    if ack is not None:
                        cmd += ['--ack', ack]
                    result = subprocess.run(cmd, capture_output=True, text=True)
                    self.assertTrue(result.stdout, result.stderr)
                    out = json.loads(result.stdout)
                    self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                    self.assertIs(out['wakeAgent'], False)
                    self.assertEqual(result.returncode == 0, ack is None)
                    self.assertEqual(result.stderr, '')
                    self.assertEqual({p.name: (p.readlink() if p.is_symlink() else p.read_bytes()) for p in root.iterdir()}, before)

    def test_v2_ack_rejects_unbound_legacy_state(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, collector, _ = self.fixture(root)
            config['expected_account'] = collector['expected_account'] = 'DifferentAccount'
            config['gate_script'] = str(Path(__file__).with_name('inbox_gate.py'))
            path.write_text(json.dumps(config))
            Path(config['collector_config']).write_text(json.dumps(collector))
            token = 'a' * 64
            state = Path(config['state'])
            state.write_text(json.dumps({'version': 1, 'request_count': 0, 'conversations': {}, 'pending': token}))
            before = state.read_bytes()
            result = subprocess.run([cheap_watcher.sys.executable, str(Path(cheap_watcher.__file__)), '--config', str(path), '--ack', token], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout)['status'], 'TIXSELLER_CONTEXT_BLOCKED')
            self.assertEqual(state.read_bytes(), before)

    def test_v2_observation_version_and_account_cannot_downgrade(self):
        from inbox_gate import SOURCES
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, collector, db = self.fixture(root)
            obs = {'schema_version': 2, 'status': 'ok', 'account': 'TestAccount', 'run_id': 'run', 'observed_at': 'now', 'monitored_usernames': [], 'conversations': [], 'request_count': 0, 'request_signature': 'empty', 'pending_targets': [], 'coverage': {s: {'status': 'checked', 'complete': True, 'context': s} for s in SOURCES}, 'source_items': {s: [] for s in SOURCES}}
            real_run = subprocess.run
            calls = []
            def fake(cmd, **kwargs):
                calls.append(cmd[1])
                if cmd[1] == config['preflight_script']:
                    data = {'status': 'TIXSELLER_CONTEXT_READY', 'database': str(db), 'actionable_holds': [], **{k: 0 for k in cheap_watcher.COUNTS}}
                elif cmd[1] == config['collector_script']:
                    tmp = root / 'new-observation'
                    tmp.write_text(json.dumps(obs))
                    tmp.replace(config['observation'])
                    data = {'status': 'ok'}
                else:
                    cmd[1] = str(Path(__file__).with_name('inbox_gate.py'))
                    return real_run(cmd, **kwargs)
                return subprocess.CompletedProcess(cmd, 0, json.dumps(data), '')
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                first, _ = cheap_watcher.check(path, None, bootstrap=True)
                self.assertEqual(first['status'], 'TIXSELLER_CONTEXT_READY')
                state = Path(config['state']).read_bytes()
                for value in (1, None, '2', 2.0, True, 'missing', 'wrong-account', 'not-object'):
                    with self.subTest(value=value):
                        original = obs
                        obs = original.copy()
                        obs.update(request_list_verified=True, inbox_verified=True)
                        if value in (1, 'missing') and type(value) is not bool:
                            obs.update(account='ChimeraElixir', monitored_usernames=['Buyer_1'])
                        if value == 'missing':
                            del obs['schema_version']
                        elif value == 'wrong-account':
                            obs['account'] = 'Other'
                        elif value == 'not-object':
                            obs = []
                        else:
                            obs['schema_version'] = value
                        calls.clear()
                        out, _ = cheap_watcher.check(path, None)
                        self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                        self.assertEqual(out['error_stage'], 'collector')
                        self.assertNotIn(config['gate_script'], calls)
                        self.assertEqual(Path(config['state']).read_bytes(), state)
                        obs = original

    def test_late_health_symlink_to_database_is_blocked(self):
        from inbox_gate import SOURCES
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, collector, db = self.fixture(root)
            before = db.read_bytes()
            obs = {'schema_version': 2, 'status': 'ok', 'account': 'TestAccount', 'run_id': 'run', 'observed_at': 'now', 'monitored_usernames': [], 'conversations': [], 'request_count': 0, 'request_signature': 'empty', 'pending_targets': [], 'coverage': {s: {'status': 'checked', 'complete': True, 'context': s} for s in SOURCES}, 'source_items': {s: [] for s in SOURCES}}
            real_run = subprocess.run
            calls = []
            def fake(cmd, **kwargs):
                calls.append(cmd[1])
                if cmd[1] == config['preflight_script']:
                    data = {'status': 'TIXSELLER_CONTEXT_READY', 'database': str(db), 'actionable_holds': [], **{k: 0 for k in cheap_watcher.COUNTS}}
                elif cmd[1] == config['collector_script']:
                    Path(config['health']).symlink_to(db)
                    Path(config['observation']).write_text(json.dumps(obs))
                    data = {'status': 'ok'}
                else:
                    cmd[1] = str(Path(__file__).with_name('inbox_gate.py'))
                    return real_run(cmd, **kwargs)
                return subprocess.CompletedProcess(cmd, 0, json.dumps(data), '')
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                out, _ = cheap_watcher.check(path, None, bootstrap=True)
            self.assertIn(config['gate_script'], calls)
            self.assertTrue(Path(config['state']).exists())
            self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
            self.assertEqual(out['error_stage'], 'health')
            self.assertTrue(Path(config['health']).is_symlink())
            self.assertEqual(Path(config['health']).resolve(), db)
            self.assertEqual(db.read_bytes(), before)

    def test_database_aliases_are_rejected_before_any_writes(self):
        for key in ('state', 'observation', 'health', 'preflight_script', 'collector_script', 'gate_script', 'state.lock', 'state.poll.lock'):
            for kind in ('direct', 'symlink', 'hardlink'):
                with self.subTest(key=key, kind=kind), tempfile.TemporaryDirectory() as d:
                    root = Path(d)
                    path, config, collector, db = self.fixture(root)
                    before = db.read_bytes()
                    alias = root / 'alias'
                    if kind == 'symlink':
                        alias.symlink_to(db)
                    elif kind == 'hardlink':
                        import os
                        os.link(db, alias)
                    else:
                        alias = db
                    if key.startswith('state.'):
                        config['state'] = str(root / 'state')
                        lock = Path(config['state'] + key[len('state'):])
                        if kind == 'direct':
                            collector['database'] = str(lock)
                            db.rename(lock)
                            db = lock
                        elif kind == 'symlink':
                            lock.symlink_to(db)
                        else:
                            os.link(db, lock)
                    else:
                        config[key] = str(alias)
                        if key == 'observation':
                            collector['output'] = str(alias)
                    path.write_text(json.dumps(config))
                    Path(config['collector_config']).write_text(json.dumps(collector))
                    with patch('cheap_watcher.subprocess.run') as run:
                        out, _ = cheap_watcher.check(path, None)
                    self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                    self.assertEqual(out['error_stage'], 'config')
                    run.assert_not_called()
                    self.assertEqual(db.read_bytes(), before)

    def test_collector_config_and_preflight_database_binding(self):
        cases = [('expected_account', 'Other'), ('output', '/wrong/output'), ('output', 'relative'), ('database', 'relative'), ('database', '/bad\u0000db'), ('database', None), ('object', [])]
        for key, value in cases:
            with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                path, config, collector, db = self.fixture(root)
                if key == 'object':
                    collector = value
                else:
                    collector[key] = value
                Path(config['collector_config']).write_text(json.dumps(collector))
                before = {p.name: p.read_bytes() for p in root.iterdir()}
                with patch('cheap_watcher.subprocess.run') as run:
                    result, _ = cheap_watcher.check(path, None)
                self.assertEqual(result['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                self.assertEqual(result['error_stage'], 'config')
                run.assert_not_called()
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, collector, db = self.fixture(root)
            data = {'status': 'TIXSELLER_CONTEXT_READY', 'database': str(root / 'other.db'), 'actionable_holds': [], **{k: 0 for k in cheap_watcher.COUNTS}}
            with patch('cheap_watcher.subprocess.run', return_value=subprocess.CompletedProcess([], 0, json.dumps(data), '')) as run:
                result, _ = cheap_watcher.check(path, None)
            self.assertEqual(result['status'], 'TIXSELLER_CONTEXT_BLOCKED')
            self.assertEqual(result['error_stage'], 'preflight')
            self.assertEqual(run.call_count, 1)
            self.assertFalse(Path(config['state']).exists())

    def test_invalid_mode_and_account_cause_no_invocation_or_writes(self):
        cases = [({'schema_version': v, 'expected_account': 'TestAccount'}, False, None) for v in (1, True, 2.0, '2', None, 3)]
        cases += [({'schema_version': 2, 'expected_account': v}, False, None) for v in (None, '', 'bad/name', 42)]
        cases += [({'schema_version': 2}, False, None), ({'bootstrap': True}, False, None), ({'migrate': True}, False, None), ({}, True, None), ({'schema_version': 2, 'expected_account': 'TestAccount'}, True, 'abc')]
        for extra, bootstrap, ack in cases:
            with self.subTest(extra=extra, bootstrap=bootstrap, ack=ack), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                config = {k: str(root / k) for k in cheap_watcher.KEYS}
                config.update(extra)
                path = root / 'config.json'
                path.write_text(json.dumps(config))
                before = {p.name: p.read_bytes() for p in root.iterdir()}
                with patch('cheap_watcher.subprocess.run') as run:
                    out, _ = cheap_watcher.check(path, ack, bootstrap)
                self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                self.assertEqual(out['error_stage'], 'config')
                run.assert_not_called()
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)

    def test_bad_account_does_not_overwrite_fallback_database(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config_path = root / 'config.json'
            db = Path(str(config_path) + '.health.json')
            db.write_bytes(b'synthetic database sentinel')
            config = {k: str(root / k) for k in cheap_watcher.KEYS}
            config.update(schema_version=2, expected_account='bad/name')
            Path(config['collector_config']).write_text(json.dumps({'database': str(db)}))
            config_path.write_text(json.dumps(config))
            out, _ = cheap_watcher.check(config_path, None)
            self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
            self.assertEqual(db.read_bytes(), b'synthetic database sentinel')

    def test_explicit_v2_bootstrap_ack_unchanged(self):
        from buyer_context import open_db
        from inbox_gate import SOURCES
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            db = root / 'buyers.db'
            with open_db(db, allow_create=True):
                pass
            config = {k: str(root / k) for k in cheap_watcher.KEYS}
            config.update(schema_version=2, expected_account='TestAccount')
            config_path = root / 'config.json'
            config_path.write_text(json.dumps(config))
            Path(config['collector_config']).write_text(json.dumps({'expected_account': 'TestAccount', 'database': str(db), 'output': config['observation']}))
            obs = {'schema_version': 2, 'status': 'ok', 'account': 'TestAccount', 'run_id': 'run', 'observed_at': 'now', 'monitored_usernames': [], 'conversations': [], 'request_count': 0, 'request_signature': 'empty', 'pending_targets': [], 'coverage': {s: {'status': 'checked', 'complete': True, 'context': s} for s in SOURCES}, 'source_items': {s: [] for s in SOURCES}}
            real_run = subprocess.run
            def fake(cmd, **kwargs):
                if cmd[1] == config['preflight_script']:
                    data = {'status': 'TIXSELLER_CONTEXT_READY', 'database': str(db), 'actionable_holds': [], **{k: 0 for k in cheap_watcher.COUNTS}}
                elif cmd[1] == config['collector_script']:
                    tmp = root / 'new-observation'
                    tmp.write_text(json.dumps(obs))
                    tmp.replace(config['observation'])
                    data = {'status': 'ok'}
                else:
                    cmd[1] = str(Path(__file__).with_name('inbox_gate.py'))
                    return real_run(cmd, **kwargs)
                return subprocess.CompletedProcess(cmd, 0, json.dumps(data), '')
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                first, rc = cheap_watcher.check(config_path, None, bootstrap=True)
                self.assertEqual((rc, first['status']), (0, 'TIXSELLER_CONTEXT_READY'))
                self.assertEqual(first['scan_kind'], 'hourly_full_scan_due')
                self.assertIs(first['wakeAgent'], True)
                token = first['pending_fingerprint']
                ack, rc = cheap_watcher.check(config_path, token)
                self.assertEqual((rc, ack['status'], ack['reasons']), (0, 'TIXSELLER_CONTEXT_READY', ['acknowledged']))
                unchanged, rc = cheap_watcher.check(config_path, None)
                self.assertEqual((rc, unchanged['status']), (0, 'TIXSELLER_CONTEXT_READY'))
                self.assertIs(unchanged['wakeAgent'], False)


class BlockerAlertTest(unittest.TestCase):
    fixture = CheapWatcherV2Test.fixture
    poll_fixture = CheapWatcherV2Test.poll_fixture
    def alert_fixture(self, root):
        path, config, collector, db = self.fixture(root)
        config['alerts'] = {'target': 'telegram:123456', 'state': str(root / 'receipts.json'), 'report': str(root / 'alert.txt')}
        path.write_text(json.dumps(config))
        return path, config

    def test_dangling_protected_lock_aliases_block_initialization(self):
        for suffix in ('.lock', '.poll.lock', 'alert.lock'):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                path, config = self.alert_fixture(root)
                alerts = config['alerts']
                if suffix == 'alert.lock':
                    lock = Path(alerts['state'] + '.lock')
                    target = Path(alerts['report'])
                else:
                    lock = Path(config['state'] + suffix)
                    target = Path(alerts['state'])
                lock.symlink_to(target)
                before = {p.name: (p.readlink() if p.is_symlink() else p.read_bytes()) for p in root.iterdir()}
                with patch('cheap_watcher.subprocess.run') as run:
                    out, _ = cheap_watcher.check(path, None, initialize_alerts=True)
                self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                self.assertEqual(out['error_stage'], 'config')
                run.assert_not_called()
                self.assertFalse(target.exists())
                self.assertFalse(Path(alerts['state']).exists())
                self.assertEqual({p.name: (p.readlink() if p.is_symlink() else p.read_bytes()) for p in root.iterdir()}, before)

    def test_duplicate_incidents_cannot_hide_pending_intent(self):
        import hashlib
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, calls, fake = self.poll_fixture(root)
            config['alerts'] = {'target': 'telegram:123456', 'state': str(root / 'receipts.json'), 'report': str(root / 'alert.txt')}
            path.write_text(json.dumps(config))
            cheap_watcher.check(path, None, initialize_alerts=True)
            with patch('cheap_watcher.subprocess.run', side_effect=fake):
                ready, _ = cheap_watcher.check(path, None, bootstrap=True)
            self.assertTrue(ready['wakeAgent'])
            pending = Path(config['state']).read_bytes()
            key = hashlib.sha256(b'["preflight","ValueError","watcher"]').hexdigest()
            row = {'status': 'pending', 'fingerprint': key, 'stage': 'preflight', 'type': 'ValueError'}
            state = Path(config['alerts']['state'])
            state.write_text('{"version":1,"target":"telegram:123456","incidents":' + json.dumps({key: row}) + ',"incidents":{}}')
            before = state.read_bytes()
            sends = []
            def transport(cmd, **kwargs):
                if cmd[0] != 'hermes':
                    return subprocess.CompletedProcess(cmd, 1, '', '')
                sends.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'success': True, 'platform': 'telegram', 'chat_id': '123456', 'message_id': '42'}), '')
            with patch('cheap_watcher.subprocess.run', side_effect=transport):
                out, _ = cheap_watcher.check(path, None)
            self.assertEqual((out['status'], out['alert'], len(sends)), ('TIXSELLER_CONTEXT_BLOCKED', 'storageblocked', 0))
            self.assertEqual(state.read_bytes(), before)
            self.assertEqual(Path(config['state']).read_bytes(), pending)
            self.assertFalse(Path(config['alerts']['report']).exists())

    def test_nested_duplicate_receipt_keys_block_storage(self):
        import hashlib
        key = hashlib.sha256(b'["preflight","ValueError","watcher"]').hexdigest()
        row = '{"status":"sent","fingerprint":"' + key + '","stage":"preflight","type":"ValueError","receipt":{"platform":"telegram","chat_id":"123456","message_id":"42"}}'
        variants = (
            row.replace('"status":"sent"', '"status":"pending","status":"sent"'),
            row.replace('"message_id":"42"', '"message_id":"41","message_id":"42"'),
        )
        for incident in variants:
            with self.subTest(incident=incident), tempfile.TemporaryDirectory() as d:
                path, config = self.alert_fixture(Path(d))
                cheap_watcher.check(path, None, initialize_alerts=True)
                state = Path(config['alerts']['state'])
                state.write_text('{"version":1,"target":"telegram:123456","incidents":{"' + key + '":' + incident + '}}')
                before = state.read_bytes()
                with patch('cheap_watcher.subprocess.run', return_value=subprocess.CompletedProcess([], 1, '', '')) as run:
                    out, _ = cheap_watcher.check(path, None)
                self.assertEqual(out['alert'], 'storageblocked')
                self.assertEqual(state.read_bytes(), before)
                self.assertEqual(run.call_count, 1)

    def test_ambiguous_transport_receipt_remains_reserved(self):
        with tempfile.TemporaryDirectory() as d:
            path, config = self.alert_fixture(Path(d))
            cheap_watcher.check(path, None, initialize_alerts=True)
            sends = []
            def transport(cmd, **kwargs):
                if cmd[0] != 'hermes':
                    return subprocess.CompletedProcess(cmd, 1, '', '')
                sends.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, '{"success":false,"success":true,"platform":"telegram","chat_id":"123456","message_id":"42"}', '')
            with patch('cheap_watcher.subprocess.run', side_effect=transport):
                first, _ = cheap_watcher.check(path, None)
                second, _ = cheap_watcher.check(path, None)
            self.assertEqual((first['alert'], second['alert'], len(sends)), ('unknown', 'deduplicated', 1))
            state = json.loads(Path(config['alerts']['state']).read_text())
            self.assertEqual(next(iter(state['incidents'].values()))['status'], 'unknown')

    def test_initialize_only_fresh_state(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config = self.alert_fixture(root)
            before = {p.name for p in root.iterdir()}
            with patch('cheap_watcher.subprocess.run') as run:
                out, rc = cheap_watcher.check(path, None, initialize_alerts=True)
            self.assertEqual((out['status'], rc), ('TIXSELLER_CONTEXT_READY', 0))
            self.assertEqual(json.loads(Path(config['alerts']['state']).read_text()), {'version': 1, 'target': 'telegram:123456', 'incidents': {}})
            self.assertEqual({p.name for p in root.iterdir()} - before, {'receipts.json'})
            run.assert_not_called()
            before = Path(config['alerts']['state']).read_bytes()
            out, rc = cheap_watcher.check(path, None, initialize_alerts=True)
            self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
            self.assertEqual(Path(config['alerts']['state']).read_bytes(), before)

    def test_preflight_blocker_persists_intent_receipt_and_deduplicates(self):
        import fcntl
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, calls, fake = self.poll_fixture(root)
            config['alerts'] = {'target': 'telegram:123456', 'state': str(root / 'receipts.json'), 'report': str(root / 'alert.txt')}
            path.write_text(json.dumps(config))
            cheap_watcher.check(path, None, initialize_alerts=True)
            with patch('cheap_watcher.subprocess.run', side_effect=fake):
                ready, _ = cheap_watcher.check(path, None, bootstrap=True)
            self.assertTrue(ready['wakeAgent'])
            pending = Path(config['state']).read_bytes()
            sends = []
            def transport(cmd, **kwargs):
                if cmd[0] != 'hermes':
                    return subprocess.CompletedProcess(cmd, 1, '', 'secret stderr')
                sends.append(cmd)
                state = json.loads(Path(config['alerts']['state']).read_text())
                self.assertEqual(next(iter(state['incidents'].values()))['status'], 'pending')
                with open(config['alerts']['state'] + '.lock', 'a') as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'success': True, 'platform': 'telegram', 'chat_id': '123456', 'message_id': '42'}, indent=2), '')
            with patch('cheap_watcher.subprocess.run', side_effect=transport):
                first, rc = cheap_watcher.check(path, None)
                second, _ = cheap_watcher.check(path, None)
            self.assertEqual((first['status'], first['wakeAgent'], rc, first['alert']), ('TIXSELLER_CONTEXT_BLOCKED', False, 0, 'sent'))
            self.assertEqual(second['alert'], 'deduplicated')
            self.assertEqual(len(sends), 1)
            self.assertEqual(Path(config['state']).read_bytes(), pending)
            self.assertEqual(json.loads(Path(config['health']).read_text()), second)
            receipt = next(iter(json.loads(Path(config['alerts']['state']).read_text())['incidents'].values()))
            self.assertEqual(receipt['status'], 'sent')

    def test_unknown_receipts_and_missing_or_corrupt_storage_never_resend(self):
        for kind in ('timeout', 'wrong_chat', 'missing', 'corrupt'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                path, config = self.alert_fixture(root)
                cheap_watcher.check(path, None, initialize_alerts=True)
                state = Path(config['alerts']['state'])
                if kind == 'missing':
                    state.unlink()
                elif kind == 'corrupt':
                    state.write_text('{broken')
                sends = []
                def fake(cmd, **kwargs):
                    if cmd[0] != 'hermes':
                        return subprocess.CompletedProcess(cmd, 1, '', '')
                    sends.append(cmd)
                    if kind == 'timeout':
                        raise subprocess.TimeoutExpired(cmd, 25)
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({'success': True, 'platform': 'telegram', 'chat_id': 999, 'message_id': '42'}), '')
                with patch('cheap_watcher.subprocess.run', side_effect=fake):
                    first, _ = cheap_watcher.check(path, None)
                    second, _ = cheap_watcher.check(path, None)
                if kind in ('missing', 'corrupt'):
                    self.assertEqual((first['alert'], second['alert'], len(sends)), ('storageblocked', 'storageblocked', 0))
                    self.assertEqual(state.read_text() if state.exists() else None, '{broken' if kind == 'corrupt' else None)
                else:
                    self.assertEqual((first['alert'], second['alert'], len(sends)), ('unknown', 'deduplicated', 1))
                    self.assertEqual(next(iter(json.loads(state.read_text())['incidents'].values()))['status'], 'unknown')

    def test_invalid_config_aliases_and_initialization_modes_do_not_write(self):
        import os
        for kind in ('target', 'extra', 'relative', 'alias', 'hardlink', 'ack', 'bootstrap', 'migrate', 'missing'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                path, config = self.alert_fixture(root)
                alerts = config['alerts']
                if kind == 'target': alerts['target'] = 'telegram:-123456'
                if kind == 'extra': alerts['extra'] = True
                if kind == 'relative': alerts['report'] = 'relative'
                if kind == 'alias': alerts['report'] = config['state']
                if kind == 'hardlink':
                    os.link(root / 'buyers.db', root / 'linked')
                    alerts['state'] = str(root / 'linked')
                if kind == 'missing': del config['alerts']
                path.write_text(json.dumps(config))
                before = {p.name: p.read_bytes() for p in root.iterdir()}
                with patch('cheap_watcher.subprocess.run') as run:
                    out, _ = cheap_watcher.check(path, 'a' * 64 if kind == 'ack' else None,
                        bootstrap=kind == 'bootstrap', migrate=kind == 'migrate', initialize_alerts=True)
                self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_BLOCKED')
                run.assert_not_called()
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)

    def test_receipt_write_failure_keeps_pending_and_suppresses_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path, config = self.alert_fixture(Path(d))
            cheap_watcher.check(path, None, initialize_alerts=True)
            state = Path(config['alerts']['state'])
            real_save = cheap_watcher.save
            sends = []
            def flaky_save(path, value):
                if path == state and any(row['status'] == 'sent' for row in value['incidents'].values()):
                    raise OSError('synthetic receipt failure')
                return real_save(path, value)
            def transport(cmd, **kwargs):
                if cmd[0] != 'hermes':
                    return subprocess.CompletedProcess(cmd, 1, '', '')
                sends.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'success': True, 'platform': 'telegram', 'chat_id': '123456', 'message_id': '1'}), '')
            with patch('cheap_watcher.subprocess.run', side_effect=transport), patch('cheap_watcher.save', side_effect=flaky_save):
                first, _ = cheap_watcher.check(path, None)
                second, _ = cheap_watcher.check(path, None)
            self.assertEqual((first['alert'], second['alert'], len(sends)), ('unknown', 'deduplicated', 1))
            self.assertEqual(next(iter(json.loads(state.read_text())['incidents'].values()))['status'], 'pending')

    def test_late_health_link_to_poll_lock_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            path, config = self.alert_fixture(Path(d))
            cheap_watcher.check(path, None, initialize_alerts=True)
            lock = Path(config['state'] + '.poll.lock')
            def fake(cmd, **kwargs):
                Path(config['health']).symlink_to(lock)
                return subprocess.CompletedProcess(cmd, 1, '', '')
            with patch('cheap_watcher.subprocess.run', side_effect=fake):
                out, _ = cheap_watcher.check(path, None)
            self.assertEqual(out['error_stage'], 'health')
            self.assertTrue(Path(config['health']).is_symlink())
            self.assertEqual(lock.read_bytes(), b'')

    def test_failed_final_health_write_reports_sent_truthfully(self):
        with tempfile.TemporaryDirectory() as d:
            path, config = self.alert_fixture(Path(d))
            cheap_watcher.check(path, None, initialize_alerts=True)
            real_save = cheap_watcher.save
            def save(path, value):
                if path == Path(config['health']) and value.get('alert') == 'sent':
                    raise OSError('synthetic health failure')
                return real_save(path, value)
            def transport(cmd, **kwargs):
                if cmd[0] != 'hermes':
                    return subprocess.CompletedProcess(cmd, 1, '', '')
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'success': True, 'platform': 'telegram', 'chat_id': '123456', 'message_id': '1'}), '')
            with patch('cheap_watcher.subprocess.run', side_effect=transport), patch('cheap_watcher.save', side_effect=save):
                out, _ = cheap_watcher.check(path, None)
            self.assertEqual((out['error_stage'], out['alert'], out['wakeAgent']), ('health', 'sent', False))

    def test_malformed_incident_blocks_storage(self):
        with tempfile.TemporaryDirectory() as d:
            path, config = self.alert_fixture(Path(d))
            cheap_watcher.check(path, None, initialize_alerts=True)
            state = Path(config['alerts']['state'])
            value = json.loads(state.read_text())
            key = 'a' * 64
            value['incidents'][key] = {'fingerprint': key, 'status': 'sent'}
            state.write_text(json.dumps(value))
            before = state.read_bytes()
            with patch('cheap_watcher.subprocess.run', return_value=subprocess.CompletedProcess([], 1, '', '')) as run:
                out, _ = cheap_watcher.check(path, None)
            self.assertEqual(out['alert'], 'storageblocked')
            self.assertEqual(state.read_bytes(), before)
            self.assertEqual(run.call_count, 1)

class CollectorReasonAlertTest(unittest.TestCase):
    fixture = CheapWatcherV2Test.fixture
    poll_fixture = CheapWatcherV2Test.poll_fixture

    def setup_alerts(self, root):
        path, config, db, obs, calls, inner = self.poll_fixture(root)
        config['alerts'] = {'target': 'telegram:123456', 'state': str(root / 'receipts.json'), 'report': str(root / 'alert.txt')}
        path.write_text(json.dumps(config))
        cheap_watcher.check(path, None, initialize_alerts=True)
        self.reason, self.reports = None, []
        def fake(cmd, **kwargs):
            if cmd[0] == 'hermes':
                self.reports.append(json.loads(Path(config['alerts']['report']).read_text()))
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'success': True, 'platform': 'telegram', 'chat_id': '123456', 'message_id': str(len(self.reports))}), '')
            if cmd[1] == config['collector_script'] and self.reason:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'status': 'blocked', 'reason': self.reason}), '')
            return inner(cmd, **kwargs)
        return path, config, fake

    def poll(self, path, fake, reason, **kwargs):
        self.reason = reason
        with patch('cheap_watcher.subprocess.run', side_effect=fake):
            return cheap_watcher.check(path, None, **kwargs)[0]

    def test_alert_is_plain_text_not_a_json_file(self):
        with tempfile.TemporaryDirectory() as d:
            path, config, fake = self.setup_alerts(Path(d))
            sent = []
            def spy(cmd, **kwargs):
                if cmd[0] == 'hermes':
                    sent.append(cmd)
                return fake(cmd, **kwargs)
            with patch('cheap_watcher.time.sleep'):
                self.poll(path, spy, 'account_mismatch')
            self.assertNotIn('--file', sent[0])
            text = sent[0][sent[0].index('--to') + 2]
            self.assertIn('wrong Reddit account', text)
            self.assertIn('Nothing was sent', text)
            self.assertNotIn('{', text)

    def test_unloaded_dm_list_is_retried_once_before_alerting(self):
        with tempfile.TemporaryDirectory() as d:
            path, config, fake = self.setup_alerts(Path(d))
            tries = []
            def flaky(cmd, **kwargs):
                if cmd[0] != 'hermes' and cmd[1] == config['collector_script']:
                    tries.append(1)
                    self.reason = 'incomplete_known_dm_coverage' if len(tries) == 1 else None
                return fake(cmd, **kwargs)
            with patch('cheap_watcher.time.sleep'), patch('cheap_watcher.subprocess.run', side_effect=flaky):
                out = cheap_watcher.check(path, None)[0]
            self.assertEqual(len(tries), 2)
            self.assertNotEqual(out.get('error_stage'), 'collector')  # retry got past the collector; fixture gate is out of scope
            self.assertFalse([r for r in self.reports if r['stage'] == 'collector'])

    def test_collector_reason_reaches_error_health_and_report(self):
        with tempfile.TemporaryDirectory() as d:
            path, config, fake = self.setup_alerts(Path(d))
            out = self.poll(path, fake, 'account_mismatch')
            self.assertEqual((out['error_stage'], out['error_type'], out['error_reason'], out['alert']), ('collector', 'ValueError', 'account_mismatch', 'sent'))
            self.assertEqual(json.loads(Path(config['health']).read_text())['error_reason'], 'account_mismatch')
            self.assertEqual(self.reports[0]['reason'], 'account_mismatch')

    def test_unlisted_collector_reason_is_reported_as_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            path, config, fake = self.setup_alerts(Path(d))
            for raw in ('buyer said hi', None, 5):
                with self.subTest(raw=raw):
                    self.reason = None
                    out = self.poll_raw(path, config, fake, raw)
                    self.assertEqual(out['error_reason'], 'unknown')

    def poll_raw(self, path, config, fake, raw):
        def raw_fake(cmd, **kwargs):
            if cmd[1] == config['collector_script']:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'status': 'blocked', 'reason': raw}), '')
            return fake(cmd, **kwargs)
        with patch('cheap_watcher.subprocess.run', side_effect=raw_fake):
            return cheap_watcher.check(path, None)[0]

    def test_same_reason_deduplicates_but_a_different_reason_alerts(self):
        with tempfile.TemporaryDirectory() as d:
            path, config, fake = self.setup_alerts(Path(d))
            alerts = [self.poll(path, fake, r)['alert'] for r in ('account_mismatch', 'account_mismatch', 'agent_browser_timeout')]
            self.assertEqual(alerts, ['sent', 'deduplicated', 'sent'])
            self.assertEqual([r['reason'] for r in self.reports], ['account_mismatch', 'agent_browser_timeout'])

    def test_ready_run_rearms_so_a_later_outage_alerts_again(self):
        with tempfile.TemporaryDirectory() as d:
            path, config, fake = self.setup_alerts(Path(d))
            self.assertEqual(self.poll(path, fake, 'account_mismatch')['alert'], 'sent')
            ready = self.poll(path, fake, None, bootstrap=True)
            self.assertEqual(ready['status'], 'TIXSELLER_CONTEXT_READY')
            self.assertEqual(json.loads(Path(config['alerts']['state']).read_text())['incidents'], {})
            self.assertEqual(self.poll(path, fake, 'account_mismatch')['alert'], 'sent')
            self.assertEqual(len(self.reports), 2)

    def test_recovery_keeps_unknown_delivery_reserved(self):
        with tempfile.TemporaryDirectory() as d:
            path, config, fake = self.setup_alerts(Path(d))
            def lost(cmd, **kwargs):  # transport result is unreadable: incident becomes `unknown`
                return subprocess.CompletedProcess(cmd, 0, 'garbage', '') if cmd[0] == 'hermes' else fake(cmd, **kwargs)
            self.assertEqual(self.poll(path, lost, 'account_mismatch')['alert'], 'unknown')
            self.poll(path, fake, None, bootstrap=True)
            self.assertEqual(self.poll(path, fake, 'account_mismatch')['alert'], 'deduplicated')

    def test_legacy_incident_without_reason_still_validates(self):
        import hashlib
        with tempfile.TemporaryDirectory() as d:
            path, config, fake = self.setup_alerts(Path(d))
            key = hashlib.sha256(json.dumps(['collector', 'ValueError', 'watcher'], separators=(',', ':')).encode()).hexdigest()
            state = Path(config['alerts']['state'])
            body = json.loads(state.read_text())
            body['incidents'][key] = {'status': 'sent', 'fingerprint': key, 'stage': 'collector', 'type': 'ValueError',
                                      'receipt': {'platform': 'telegram', 'chat_id': '123456', 'message_id': '9'}}
            state.write_text(json.dumps(body))
            self.assertEqual(self.poll(path, fake, 'account_mismatch')['alert'], 'sent')


class UnexpectedExceptionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.config = {key: str(root / key) for key in cheap_watcher.KEYS}
        self.path = root / 'config.json'
        self.path.write_text(json.dumps(self.config))

    def test_any_unexpected_exception_blocks_without_waking_or_crashing(self):
        class Weirdé(Exception):
            pass
        for exc, name in ((AttributeError('secret text'), 'AttributeError'), (RecursionError(), 'RecursionError'),
                          (subprocess.SubprocessError('x'), 'SubprocessError'), (Weirdé('x'), 'Exception')):
            with self.subTest(name=name), patch('cheap_watcher.invoke', side_effect=exc):
                out, rc = cheap_watcher.check(self.path, None)
                self.assertEqual((out['status'], out['wakeAgent'], out['error_stage'], out['error_type'], rc),
                                 ('TIXSELLER_CONTEXT_BLOCKED', False, 'preflight', name, 0))
                self.assertNotIn('secret', json.dumps(out))
                self.assertEqual(json.loads(Path(self.config['health']).read_text())['error_type'], name)

    def test_unexpected_exception_after_the_poll_still_blocks(self):
        with patch('cheap_watcher.save', side_effect=AttributeError('x')):
            out, rc = cheap_watcher.check(self.path, None)
        self.assertEqual((out['status'], out['wakeAgent'], out['error_stage'], out['error_type']), ('TIXSELLER_CONTEXT_BLOCKED', False, 'health', 'AttributeError'))


class BrowserHealWiringTest(unittest.TestCase):
    poll_fixture = CheapWatcherV2Test.poll_fixture
    fixture = CheapWatcherV2Test.fixture

    def setup_poll(self, root, heal_status='ok', alerts=False):
        path, config, db, obs, calls, inner = self.poll_fixture(root)
        collector = json.loads(Path(config['collector_config']).read_text())
        collector.update(session='tixseller-cheap', target_id='TAB')
        Path(config['collector_config']).write_text(json.dumps(collector))
        if alerts:
            config['alerts'] = {'target': 'telegram:123456', 'state': str(root / 'receipts.json'), 'report': str(root / 'alert.txt')}
            path.write_text(json.dumps(config))
            cheap_watcher.check(path, None, initialize_alerts=True)
        heal_calls = []
        def fake(cmd, **kwargs):
            if cmd[0] == 'hermes':
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'success': True, 'platform': 'telegram', 'chat_id': '123456', 'message_id': '7'}), '')
            if cmd[1] == str(Path(cheap_watcher.__file__).with_name('browser_heal.py')):
                calls.append('heal')
                heal_calls.append((cmd, kwargs))
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'status': heal_status}), '')
            return inner(cmd, **kwargs)
        return path, config, calls, heal_calls, fake

    def test_heal_runs_after_preflight_and_before_collector(self):
        with tempfile.TemporaryDirectory() as d:
            path, config, calls, heal_calls, fake = self.setup_poll(Path(d))
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                out, _ = cheap_watcher.check(path, None, bootstrap=True)
            self.assertEqual(out['status'], 'TIXSELLER_CONTEXT_READY')
            self.assertEqual(calls[:3], [config['preflight_script'], 'heal', config['collector_script']])
            cmd, kwargs = heal_calls[0]
            self.assertEqual(cmd[2:], ['--config', config['collector_config']])
            self.assertEqual(kwargs['timeout'], 90)

    def test_blocked_heal_stops_collection_and_alerts_once(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, calls, heal_calls, fake = self.setup_poll(root, heal_status='blocked', alerts=True)
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                out, _ = cheap_watcher.check(path, None, bootstrap=True)
                again, _ = cheap_watcher.check(path, None, bootstrap=True)
            self.assertEqual((out['status'], out['error_stage'], out['wakeAgent']), ('TIXSELLER_CONTEXT_BLOCKED', 'browser', False))
            self.assertEqual((out['alert'], again['alert']), ('sent', 'deduplicated'))
            self.assertNotIn(config['collector_script'], calls)
            self.assertFalse(Path(config['state']).exists())

    def test_heal_failure_modes_block_at_browser_stage(self):
        for kind in ('timeout', 'crash', 'garbage'):
            with self.subTest(kind), tempfile.TemporaryDirectory() as d:
                path, config, calls, heal_calls, inner = self.setup_poll(Path(d))
                def fake(cmd, **kwargs):
                    if cmd[1].endswith('browser_heal.py'):
                        if kind == 'timeout':
                            raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])
                        return subprocess.CompletedProcess(cmd, 1 if kind == 'crash' else 0, '{}' if kind == 'crash' else 'nope', '')
                    return inner(cmd, **kwargs)
                with patch('cheap_watcher.subprocess.run', side_effect=fake):
                    out, _ = cheap_watcher.check(path, None)
                self.assertEqual((out['status'], out['error_stage']), ('TIXSELLER_CONTEXT_BLOCKED', 'browser'))
                self.assertNotIn(config['collector_script'], calls)


    def test_busy_browser_lock_blocks_quietly_without_touching_the_browser_or_gate(self):
        with tempfile.TemporaryDirectory() as d:
            path, config, calls, heal_calls, fake = self.setup_poll(Path(d), alerts=True)
            lock = Path(config['state']).with_name('browser.lock')
            with open(lock, 'a') as other, patch('cheap_watcher.subprocess.run', side_effect=fake):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # manual/other browser work
                outs = [cheap_watcher.check(path, None)[0] for _ in range(2)]
            for out in outs:
                self.assertEqual((out['status'], out['error_stage'], out['error_reason'], out['wakeAgent'], out['alert']),
                                 ('TIXSELLER_CONTEXT_BLOCKED', 'browser', 'browser_busy', False, 'not_applicable'))
            self.assertNotIn('heal', calls)
            self.assertNotIn(config['collector_script'], calls)
            self.assertFalse(Path(config['state']).exists())
            self.assertEqual(json.loads((Path(d) / 'receipts.json').read_text())['incidents'], {})  # no alert intent
            with patch('cheap_watcher.subprocess.run', side_effect=fake):  # released: next tick proceeds
                self.assertEqual(cheap_watcher.check(path, None, bootstrap=True)[0]['status'], 'TIXSELLER_CONTEXT_READY')

    def test_ack_does_not_need_the_browser_lock(self):
        with tempfile.TemporaryDirectory() as d:
            path, config, calls, heal_calls, fake = self.setup_poll(Path(d))
            with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                token = cheap_watcher.check(path, None, bootstrap=True)[0]['pending_fingerprint']
                with open(Path(config['state']).with_name('browser.lock'), 'a') as other:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertEqual(cheap_watcher.check(path, token)[0]['status'], 'TIXSELLER_CONTEXT_READY')

    def test_lock_is_released_after_collection_even_when_the_collector_blocks(self):
        with tempfile.TemporaryDirectory() as d:
            path, config, calls, heal_calls, fake = self.setup_poll(Path(d), heal_status='blocked')
            with patch('cheap_watcher.subprocess.run', side_effect=fake):
                self.assertEqual(cheap_watcher.check(path, None)[0]['error_stage'], 'browser')
            with open(Path(config['state']).with_name('browser.lock'), 'a') as other:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if the watcher leaked its lock


class CheckedAckTest(unittest.TestCase):
    """ACK is refused until every actionable item of the token's own observation has a disposition."""
    poll_fixture = CheapWatcherV2Test.poll_fixture
    fixture = CheapWatcherV2Test.fixture

    def call(self, path, fake, ack=None, **kwargs):
        with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
            return cheap_watcher.check(path, ack, **kwargs)

    def journal(self, root, db, **entry):
        from buyer_context import cmd_sync
        file = root / 'journal.json'
        file.write_text(json.dumps({'leads': [entry]}))
        cmd_sync(db, file)

    def baseline(self, root):
        """Bootstrapped and acknowledged; returns (config path, config, db, obs, fake)."""
        path, config, db, obs, calls, fake = self.poll_fixture(root)
        first, _ = self.call(path, fake, None, bootstrap=True)
        ack, rc = self.call(path, fake, first['pending_fingerprint'])
        self.assertEqual((rc, ack['reasons']), (0, ['acknowledged']))
        return path, config, db, obs, fake

    def changed(self, root, sig='sig2'):
        path, config, db, obs, fake = self.baseline(root)
        obs['conversations'][0]['signature'] = sig
        out, _ = self.call(path, fake)
        return path, config, db, obs, fake, out['pending_fingerprint']

    def test_missing_disposition_blocks_ack_and_keeps_pending(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, fake, token = self.changed(root)
            before = Path(config['state']).read_bytes()
            out, rc = self.call(path, fake, token)
            self.assertEqual((rc, out['status'], out['error_type']), (1, 'TIXSELLER_CONTEXT_BLOCKED', 'AckIncomplete'))
            self.assertEqual(out['incomplete'], {'missing': {'conversations': ['buyer_1']}})
            self.assertEqual(Path(config['state']).read_bytes(), before)
            self.assertEqual(json.loads(before)['pending'], token)

    def test_journaled_disposition_after_issue_allows_ack(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, fake, token = self.changed(root)
            self.journal(root, db, username='Buyer_1', status='replied', disposition='awaiting_buyer')
            out, rc = self.call(path, fake, token)
            self.assertEqual((rc, out['reasons'], out['checked']), (0, ['acknowledged'], True))
            self.assertEqual(out['checked_items'], {'conversations': 1, 'comments': 0, 'requests': 0})
            self.assertNotIn('legacy_unchecked', out)
            self.assertIsNone(json.loads(Path(config['state']).read_text())['pending'])

    def test_disposition_recorded_before_the_token_does_not_count(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, fake = self.baseline(root)
            self.journal(root, db, username='Buyer_1', status='old', disposition='handled')
            obs['conversations'][0]['signature'] = 'sig2'
            token = self.call(path, fake)[0]['pending_fingerprint']
            out, rc = self.call(path, fake, token)
            self.assertEqual((rc, out['incomplete']), (1, {'missing': {'conversations': ['buyer_1']}}))

    def test_unrecognised_disposition_text_is_missing_and_unknown_send_blocks(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, fake, token = self.changed(root)
            self.journal(root, db, username='Buyer_1', status='a', disposition='replied, probably')
            self.assertEqual(self.call(path, fake, token)[0]['incomplete'], {'missing': {'conversations': ['buyer_1']}})
            self.journal(root, db, username='Buyer_1', status='b', disposition='unknown_send')
            out, rc = self.call(path, fake, token)
            self.assertEqual((rc, out['incomplete']), (1, {'unknown_send': {'conversations': ['buyer_1']}}))
            self.journal(root, db, username='Buyer_1', status='c', disposition='handled')  # reconciled later: latest wins
            self.assertEqual(self.call(path, fake, token)[1], 0)

    def test_unknown_send_beats_a_hold(self):
        from buyer_context import cmd_control
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, fake, token = self.changed(root)
            self.journal(root, db, username='Buyer_1', status='a', disposition='unknown_send')
            cmd_control(db, 'Buyer_1', 'needs_owner', 'synthetic hold')
            out, rc = self.call(path, fake, token)
            self.assertEqual((rc, out['incomplete']), (1, {'unknown_send': {'conversations': ['buyer_1']}}))

    def test_held_buyer_needs_no_disposition_and_is_never_released(self):
        from buyer_context import cmd_control, open_db
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, fake = self.baseline(root)
            cmd_control(db, 'Buyer_1', 'human_owned', 'synthetic hold')
            obs['conversations'][0].update(signature='sig2', control_state='human_owned', automation_allowed=False)
            token = self.call(path, fake)[0]['pending_fingerprint']
            out, rc = self.call(path, fake, token)
            self.assertEqual((rc, out['checked_items']['conversations']), (0, 0))
            with open_db(db) as conn:
                self.assertEqual(conn.execute("select control_state from buyers where canonical_username='buyer_1'").fetchone()[0], 'human_owned')

    def test_hold_set_during_the_run_counts_as_disposition(self):
        from buyer_context import cmd_control
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, fake, token = self.changed(root)
            cmd_control(db, 'Buyer_1', 'needs_owner', 'synthetic hold')
            self.assertEqual(self.call(path, fake, token)[1], 0)

    def test_pending_requests_need_a_disposition_by_native_id(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, fake = self.baseline(root)
            obs['source_items']['main_requests'] = [{'native_id': 'req-1', 'signature': 'a'}]
            token = self.call(path, fake)[0]['pending_fingerprint']
            out, rc = self.call(path, fake, token)
            self.assertEqual((rc, out['incomplete']), (1, {'missing': {'requests': ['req-1']}}))
            self.journal(root, db, username='Buyer_1', target_id='req-1', disposition='verified_accepted_awaiting_reply')
            self.assertEqual(self.call(path, fake, token)[0]['checked_items'], {'conversations': 0, 'comments': 0, 'requests': 1})

    def test_unacked_items_carry_into_the_newer_token_with_their_own_marks(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, fake, old = self.changed(root)
            self.journal(root, db, username='Buyer_1', status='a', disposition='handled')  # handles sig2 ...
            obs['conversations'][0]['signature'] = 'sig3'  # ... but the buyer wrote again before ACK
            obs['source_items']['main_requests'] = [{'native_id': 'req-1', 'signature': 'a'}]
            new = self.call(path, fake)[0]['pending_fingerprint']
            self.assertNotEqual(old, new)
            self.assertEqual(self.call(path, fake, old)[1], 1)  # stale token still rejected
            out, rc = self.call(path, fake, new)
            self.assertEqual((rc, out['incomplete']), (1, {'missing': {'conversations': ['buyer_1'], 'requests': ['req-1']}}))

    def test_unchanged_poll_keeps_the_token_bound_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, fake, token = self.changed(root)
            manifest = Path(config['state'] + '.pending.json')
            before = manifest.read_bytes()
            self.assertEqual(self.call(path, fake)[0]['pending_fingerprint'], token)
            self.assertEqual(manifest.read_bytes(), before)
            data = json.loads(before)
            self.assertEqual(data['token'], token)
            self.assertEqual(data['observation']['conversations'][0]['signature'], 'sig2')
            self.assertEqual(manifest.stat().st_mode & 0o077, 0)

    def test_tampered_manifest_blocks_ack(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, fake, token = self.changed(root)
            self.journal(root, db, username='Buyer_1', status='a', disposition='handled')
            manifest = Path(config['state'] + '.pending.json')
            data = json.loads(manifest.read_text())
            data['items']['conversations'] = {}
            manifest.write_text(json.dumps(data))
            out, rc = self.call(path, fake, token)
            self.assertEqual((rc, out['status']), (1, 'TIXSELLER_CONTEXT_BLOCKED'))
            self.assertEqual(json.loads(Path(config['state']).read_text())['pending'], token)

    def test_token_without_manifest_acks_as_legacy_unchecked(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, fake, token = self.changed(root)
            Path(config['state'] + '.pending.json').unlink()  # token issued by the previously deployed code
            out, rc = self.call(path, fake, token)
            self.assertEqual((rc, out['legacy_unchecked']), (0, True))
            self.assertNotIn('checked', out)

    def test_our_own_last_message_is_not_an_item(self):
        prior = {'version': 1, 'conversations': {'buyer_1': {'signature': 'old'}, 'buyer_2': {'signature': 'old'}}}
        rows = [{'username': 'Buyer_1', 'signature': 'new', 'automation_allowed': True, 'last_from_us': True},
                {'username': 'Buyer_2', 'signature': 'new', 'automation_allowed': True, 'last_from_us': False}]
        self.assertEqual(cheap_watcher._items(prior, {'conversations': rows})['conversations'], {'buyer_2'})

    def test_unreadable_database_blocks_when_items_are_expected(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, config, db, obs, fake, token = self.changed(root)
            db.unlink()
            out, rc = self.call(path, fake, token)
            self.assertEqual((rc, out['status']), (1, 'TIXSELLER_CONTEXT_BLOCKED'))
            self.assertEqual(json.loads(Path(config['state']).read_text())['pending'], token)


class CheckedAckV1Test(unittest.TestCase):
    """The deployed v1 state: comment items come from new_comments, request identities are not observable."""

    def test_new_comments_need_a_disposition_by_comment_id(self):
        from buyer_context import cmd_sync, open_db
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            db = root / 'buyers.db'
            with open_db(db, allow_create=True):
                pass
            seed = root / 'seed.json'
            seed.write_text(json.dumps({'leads': [{'username': 'Buyer_1', 'status': 'initial'}]}))
            cmd_sync(db, seed)
            config = {k: str(root / k) for k in cheap_watcher.KEYS}
            path = root / 'config.json'
            path.write_text(json.dumps(config))
            Path(config['collector_config']).write_text('{}')
            obs = {'status': 'ok', 'account': 'ChimeraElixir', 'request_count': 2, 'request_list_verified': True, 'inbox_verified': True,
                   'monitored_usernames': ['Buyer_1'], 'comments_signature': 'c1', 'new_comments': [],
                   'conversations': [{'username': 'Buyer_1', 'signature': 's1', 'ticket_related': True, 'automation_allowed': True}]}
            real_run = subprocess.run
            def fake(cmd, **kwargs):
                if cmd[1] == config['preflight_script']:
                    data = {'status': 'TIXSELLER_CONTEXT_READY', 'database': str(db), 'actionable_holds': [], **{k: 0 for k in cheap_watcher.COUNTS}}
                elif cmd[1] == config['collector_script']:
                    Path(config['observation']).write_text(json.dumps(obs))
                    data = {'status': 'ok'}
                else:
                    cmd[1] = str(Path(__file__).with_name('inbox_gate.py'))
                    return real_run(cmd, **kwargs)
                return subprocess.CompletedProcess(cmd, 0, json.dumps(data), '')
            def call(ack=None):
                with patch('cheap_watcher.subprocess.run', side_effect=fake), patch('cheap_watcher.time.time', return_value=360000):
                    return cheap_watcher.check(path, ack)
            self.assertEqual(call(call()[0]['pending_fingerprint'])[1], 0)  # initial observation is a baseline
            obs.update(comments_signature='c2', new_comments=[{'post_url': 'https://www.reddit.com/r/x/comments/abc/t/', 'comment_id': 't1_new', 'author': 'Buyer_2', 'parent_id': 't3_abc'}])
            first, _ = call()
            self.assertIn('comments_changed', first['reasons'])
            token = first['pending_fingerprint']
            out, rc = call(token)
            self.assertEqual((rc, out['incomplete']), (1, {'missing': {'comments': ['t1_new']}}))
            journal = root / 'journal.json'
            journal.write_text(json.dumps({'leads': [{'username': 'Buyer_2', 'target_id': 't1_new', 'url': 'https://www.reddit.com/r/x/comments/abc/t/t1_new', 'disposition': 'excluded_with_evidence'}]}))
            cmd_sync(db, journal)
            out, rc = call(token)
            self.assertEqual((rc, out['checked_items']['comments']), (0, 1))
            self.assertEqual(out['unchecked_requests'], 2)  # v1 observations carry no request identities


if __name__ == '__main__':
    unittest.main()
