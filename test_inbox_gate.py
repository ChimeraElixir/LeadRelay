import json
import contextlib
import io
import multiprocessing
import os
import signal
from unittest import mock
import fcntl
import subprocess
import tempfile
import unittest
from pathlib import Path
import sys

SCRIPT = Path(__file__).with_name('inbox_gate.py')


def gate_child(argv, phase, reached, release, result_pipe):
    import inbox_gate

    real_replace = os.replace
    real_flock = fcntl.flock

    def replace(src, dst):
        if phase == 'fail':
            raise OSError('injected replacement failure')
        if phase == 'before':
            reached.set()
            release.recv()
        real_replace(src, dst)
        if phase == 'after':
            reached.set()
            release.recv()

    def flock(fd, operation):
        if phase == 'contended' and operation == fcntl.LOCK_EX:
            try:
                real_flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                reached.set()  # Real kernel rejection proves the other process owns the lock.
            else:
                raise AssertionError('expected lock contention')
        return real_flock(fd, operation)

    output = io.StringIO()
    try:
        with mock.patch.object(sys, 'argv', ['inbox_gate.py', *argv]), \
             mock.patch.object(inbox_gate.os, 'replace', replace), \
             mock.patch.object(inbox_gate.fcntl, 'flock', flock), \
             contextlib.redirect_stdout(output):
            rc = inbox_gate.main()
        result_pipe.send((rc, json.loads(output.getvalue())))
    finally:
        result_pipe.close()


class InboxGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / 'state.json'
        self.obs = self.root / 'observation.json'
        self.data = {'status': 'ok', 'account': 'ChimeraElixir', 'request_count': 0,
                     'request_list_verified': True, 'inbox_verified': True,
                     'conversations': [], 'monitored_usernames': ['Buyer_1']}

    def run_gate(self, *args):
        p = subprocess.run([sys.executable, str(SCRIPT), '--state', str(self.state), *args], capture_output=True, text=True)
        return p.returncode, json.loads(p.stdout)

    def observe(self):
        self.obs.write_text(json.dumps(self.data))
        return self.run_gate('--observation', str(self.obs))

    def test_first_ack_unchanged(self):
        rc, first = self.observe()
        self.assertEqual(rc, 0)
        self.assertTrue(first['wakeAgent'])
        self.assertEqual(self.run_gate('--ack', first['pending_fingerprint'])[0], 0)
        self.assertFalse(self.observe()[1]['wakeAgent'])

    def test_change_repeats_and_stale_ack_fails(self):
        first = self.observe()[1]['pending_fingerprint']
        self.data['conversations'] = [{'username': 'Buyer_1', 'signature': 'sig1', 'ticket_related': True, 'automation_allowed': True}]
        second = self.observe()[1]
        self.assertTrue(second['wakeAgent'])
        self.assertNotEqual(first, second['pending_fingerprint'])
        before = self.state.read_bytes()
        self.assertEqual(self.run_gate('--ack', first)[0], 1)
        self.assertEqual(before, self.state.read_bytes())
        self.assertEqual(self.observe()[1]['pending_fingerprint'], second['pending_fingerprint'])
        self.assertEqual(self.run_gate('--ack', second['pending_fingerprint'])[0], 0)
        self.assertFalse(self.observe()[1]['wakeAgent'])
        self.data['conversations'][0]['signature'] = 'sig2'
        self.assertTrue(self.observe()[1]['wakeAgent'])

    def test_our_own_last_message_is_recorded_without_waking(self):
        # owner: the bot should only look at previews; a preview where we spoke last needs no reply
        first = self.observe()[1]['pending_fingerprint']
        self.run_gate('--ack', first)
        row = {'username': 'Buyer_1', 'signature': 'sig1', 'ticket_related': True, 'automation_allowed': True, 'last_from_us': True}
        self.data['conversations'] = [row]
        self.assertFalse(self.observe()[1]['wakeAgent'])
        row.update(signature='sig2', last_from_us=False)  # the buyer replied
        self.assertTrue(self.observe()[1]['wakeAgent'])
        self.data['conversations'] = [{**row, 'last_from_us': 'yes'}]
        self.assertEqual(self.observe()[0], 1)  # non-bool flag is rejected

    def test_blocked_invalid_preserve_state(self):
        self.observe()
        before = self.state.read_bytes()
        for change in ({'status': 'blocked'}, {'account': ''}, {'request_list_verified': False},
                       {'inbox_verified': False}, {'request_count': None}, {'request_count': True},
                       {'monitored_usernames': []}, {'conversations': None}):
            original = self.data.copy()
            self.data.update(change)
            rc, out = self.observe()
            self.assertFalse(out['wakeAgent'])
            self.assertEqual(out['status'], 'BLOCKED')
            self.assertEqual(rc, 0 if change.get('status') == 'blocked' else 1)
            self.assertEqual(before, self.state.read_bytes())
            self.data = original

    def test_held_disappearance_and_request_changes(self):
        self.data['conversations'] = [{'username': 'Buyer_1', 'signature': 'sig', 'ticket_related': True, 'automation_allowed': False}]
        first = self.observe()[1]
        self.assertIn('holds_present', first['reasons'])
        self.run_gate('--ack', first['pending_fingerprint'])
        self.data['conversations'] = []
        self.assertFalse(self.observe()[1]['wakeAgent'])
        self.data['conversations'] = [{'username': 'Buyer_1', 'signature': 'sig', 'ticket_related': True, 'automation_allowed': True}]
        released = self.observe()[1]
        self.assertFalse(released['wakeAgent'])  # A flag is not permission to reply, and not a reason to wake.
        self.assertNotIn('holds_present', released['reasons'])  # the owner's release (via buyer_context) is not latched
        self.assertTrue(json.loads(self.state.read_text())['conversations']['buyer_1']['automation_allowed'])
        self.data['request_count'] = 2
        new = self.observe()[1]
        self.assertTrue(new['wakeAgent'])
        self.assertIn('requests_changed', new['reasons'])
        self.run_gate('--ack', new['pending_fingerprint'])
        self.data['request_count'] = 0
        self.assertFalse(self.observe()[1]['wakeAgent'])
        self.data['request_count'] = 2
        self.assertTrue(self.observe()[1]['wakeAgent'])

    def test_request_identity_and_periodic_epoch(self):
        self.data.update(request_count=1, request_signature='request-a', full_scan_epoch='10')
        first = self.observe()[1]
        self.run_gate('--ack', first['pending_fingerprint'])
        self.assertFalse(self.observe()[1]['wakeAgent'])
        self.data['request_signature'] = 'request-b'
        changed = self.observe()[1]
        self.assertTrue(changed['wakeAgent'])
        self.assertIn('requests_changed', changed['reasons'])
        self.run_gate('--ack', changed['pending_fingerprint'])
        self.data['full_scan_epoch'] = '11'
        changed = self.observe()[1]
        self.assertTrue(changed['wakeAgent'])
        self.assertIn('periodic_full_scan', changed['reasons'])
        self.run_gate('--ack', changed['pending_fingerprint'])
        self.assertFalse(self.observe()[1]['wakeAgent'])
        for key in ('request_signature', 'full_scan_epoch'):
            saved = self.data[key]
            self.data[key] = '  '
            self.assertEqual(self.observe()[1]['status'], 'BLOCKED')
            self.data[key] = saved

    def test_comments_signature_wakes_once_then_quiet_after_ack(self):
        self.data['comments_signature'] = 'c1'
        first = self.observe()[1]
        self.assertEqual(first['reasons'], ['initial_observation', 'pending_handling'])  # first tick is not comments_changed
        self.run_gate('--ack', first['pending_fingerprint'])
        self.assertFalse(self.observe()[1]['wakeAgent'])
        self.data['comments_signature'] = 'c2'
        changed = self.observe()[1]
        self.assertTrue(changed['wakeAgent'])
        self.assertIn('comments_changed', changed['reasons'])
        self.assertEqual(json.loads(self.state.read_text())['comments_signature'], 'c2')
        self.assertTrue(self.observe()[1]['wakeAgent'])  # pending until acknowledged
        self.run_gate('--ack', changed['pending_fingerprint'])
        self.assertFalse(self.observe()[1]['wakeAgent'])

    def comments(self, *ids):
        self.data['new_comments'] = [{'post_url': 'https://example.invalid/p', 'comment_id': i, 'author': 'x', 'parent_id': 't3_p'} for i in ids]
        self.data['comments_signature'] = 'sig-' + ','.join(sorted(ids))
        return self.observe()[1]

    def test_handled_comments_shrinking_the_set_do_not_wake(self):
        first = self.comments('t1_a', 't1_b')
        self.assertTrue(first['wakeAgent'])
        self.run_gate('--ack', first['pending_fingerprint'])
        shrunk = self.comments()  # journaled/handled comments left the new set
        self.assertFalse(shrunk['wakeAgent'])
        self.assertNotIn('comments_changed', shrunk['reasons'])
        self.assertEqual(json.loads(self.state.read_text())['comments_signature'], 'sig-')
        fresh = self.comments('t1_c')
        self.assertTrue(fresh['wakeAgent'])
        self.assertIn('comments_changed', fresh['reasons'])
        self.run_gate('--ack', fresh['pending_fingerprint'])
        self.comments('t1_a', 't1_b')
        self.run_gate('--ack', self.observe()[1]['pending_fingerprint'])
        self.assertFalse(self.comments('t1_a')['wakeAgent'])  # subset of the previous set
        grown = self.comments('t1_a', 't1_d')
        self.assertIn('comments_changed', grown['reasons'])

    def test_live_shaped_v1_state_without_comment_ids_validates_and_wakes_only_for_new_ids(self):
        row = {'signature': 'sig1', 'ticket_related': True, 'automation_allowed': True}
        self.state.write_text(json.dumps({'version': 1, 'request_count': 0, 'pending': None, 'conversations': {'buyer_1': row},
                                          'comments_signature': 'old', 'full_scan_epoch': '100', 'request_signature': 'r1'}))
        self.data.update(conversations=[{'username': 'Buyer_1', **row}], request_signature='r1', full_scan_epoch='100')
        self.assertFalse(self.comments()['wakeAgent'])  # signature differs but nothing new to show
        self.assertEqual(json.loads(self.state.read_text())['comment_ids'], [])
        self.state.write_text(json.dumps({**json.loads(self.state.read_text()), 'comments_signature': 'old'}))
        self.assertTrue(self.comments('t1_a')['wakeAgent'])

    def test_invalid_new_comments_block_and_preserve_state(self):
        self.observe()
        before = self.state.read_bytes()
        for bad in (None, {}, [None], [{}], [{'comment_id': ''}], [{'comment_id': 5}]):
            self.data['new_comments'], self.data['comments_signature'] = bad, 'c9'
            self.assertEqual(self.observe()[1]['status'], 'BLOCKED')
            self.assertEqual(before, self.state.read_bytes())

    def test_v1_hold_release_is_not_latched_but_rehold_is_observed(self):
        row = lambda allowed: [{'username': 'Buyer_1', 'signature': 'sig', 'ticket_related': True, 'automation_allowed': allowed}]
        def held():
            return json.loads(self.state.read_text())['conversations']['buyer_1']['automation_allowed']
        self.data['conversations'] = row(False)
        self.run_gate('--ack', self.observe()[1]['pending_fingerprint'])
        self.data['conversations'] = row(True)
        self.assertNotIn('holds_present', self.observe()[1]['reasons'])
        self.assertTrue(held())
        self.data['conversations'] = row(False)
        self.assertIn('holds_present', self.observe()[1]['reasons'])
        self.assertFalse(held())

    def test_v1_pending_token_is_unique_per_episode_and_old_ack_stays_rejected(self):
        row = lambda sig: [{'username': 'Buyer_1', 'signature': sig, 'ticket_related': True, 'automation_allowed': True}]
        self.data['conversations'] = row('s1')
        t1 = self.observe()[1]['pending_fingerprint']
        self.assertEqual(self.run_gate('--ack', t1)[0], 0)
        self.data['conversations'] = row('s2')
        self.run_gate('--ack', self.observe()[1]['pending_fingerprint'])
        self.data['conversations'] = row('s1')  # state is byte-identical to the first episode's
        t3 = self.observe()[1]['pending_fingerprint']
        self.assertNotEqual(t1, t3)
        before = self.state.read_bytes()
        self.assertEqual(self.run_gate('--ack', t1)[0], 1)  # replayed stale ack
        self.assertEqual(before, self.state.read_bytes())
        self.assertEqual(self.run_gate('--ack', t3)[0], 0)

    def test_old_state_without_comments_signature_loads_and_stays_quiet(self):
        first = self.observe()[1]
        self.run_gate('--ack', first['pending_fingerprint'])
        self.assertNotIn('comments_signature', json.loads(self.state.read_text()))
        self.assertFalse(self.observe()[1]['wakeAgent'])
        self.data['comments_signature'] = 'c1'  # first signature after rollout wakes once
        self.assertIn('comments_changed', self.observe()[1]['reasons'])

    def test_invalid_comments_signature_blocks_and_preserves_state(self):
        self.observe()
        before = self.state.read_bytes()
        for bad in ('', '  ', 5, None):
            self.data['comments_signature'] = bad
            out = self.observe()[1]
            self.assertEqual(out['status'], 'BLOCKED')
            self.assertEqual(before, self.state.read_bytes())
        self.state.write_text(json.dumps({**json.loads(before), 'comments_signature': ''}))
        self.assertEqual(self.run_gate('--observation', str(self.obs))[1]['status'], 'BLOCKED')

    def test_cli_waits_for_state_lock_before_ack(self):
        token = self.observe()[1]['pending_fingerprint']
        with open(str(self.state) + '.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            proc = subprocess.Popen([sys.executable, str(SCRIPT), '--state', str(self.state), '--ack', token], stdout=subprocess.PIPE, text=True)
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    proc.communicate(timeout=0.2)
                self.assertEqual(json.loads(self.state.read_text())['pending'], token)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0)

    def test_bad_state_and_invalid_conversation_fail_closed(self):
        self.state.write_text('{broken')
        before = self.state.read_bytes()
        rc, out = self.observe()
        self.assertEqual(rc, 1)
        self.assertEqual(out['status'], 'BLOCKED')
        self.assertFalse(out['wakeAgent'])
        self.assertEqual(before, self.state.read_bytes())
        self.state.unlink()
        for row in ({'username': 'bad/name', 'signature': 'x', 'ticket_related': True, 'automation_allowed': True},
                    {'username': 'Buyer_1', 'signature': ' ', 'ticket_related': True, 'automation_allowed': True},
                    {'username': 'Other', 'signature': 'x', 'ticket_related': True, 'automation_allowed': True}):
            self.data['conversations'] = [row]
            self.assertEqual(self.observe()[1]['status'], 'BLOCKED')
            self.assertFalse(self.state.exists())

class InboxGateV2Test(unittest.TestCase):
    run_gate = InboxGateTest.run_gate
    SOURCES = ('main_requests', 'additional_requests', 'known_dms', 'notifications', 'owned_comments')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / 'state.json'
        self.obs = self.root / 'observation.json'
        self.data = {'schema_version': 2, 'status': 'ok', 'account': 'TestAccount',
                     'run_id': 'run', 'observed_at': 'now', 'monitored_usernames': [],
                     'conversations': [], 'request_count': 0, 'request_signature': 'empty',
                     'full_scan_epoch': 'epoch1', 'pending_targets': [],
                     'coverage': {s: {'status': 'checked', 'complete': True, 'context': s} for s in self.SOURCES},
                     'source_items': {s: [] for s in self.SOURCES}}

    def poll(self, *args):
        self.obs.write_text(json.dumps(self.data))
        return self.run_gate('--observation', str(self.obs), '--expected-account', 'TestAccount', *args)

    def test_missing_control_and_invalid_legacy_markers_block_both_paths(self):
        self.data['monitored_usernames'] = ['Buyer']
        self.data['conversations'] = [{'username': 'Buyer', 'signature': 's', 'ticket_related': True,
                                       'automation_allowed': False, 'control_state': 'human_owned'}]
        token = self.poll('--bootstrap')[1]['pending_fingerprint']
        original = json.loads(self.state.read_text())
        for marker in (None, False, 1, 'true', True):
            for operation in ('ack', 'observe'):
                with self.subTest(marker=marker, operation=operation):
                    broken = json.loads(json.dumps(original))
                    row = broken['conversations']['buyer']
                    del row['control_state']
                    if marker is not None:
                        row['legacy_v1'] = marker
                    if marker is True:
                        row['unexpected'] = 'extra'
                    self.state.write_text(json.dumps(broken))
                    before = self.state.read_bytes()
                    if operation == 'ack':
                        rc, out = self.run_gate('--ack', token, '--expected-account', 'TestAccount')
                    else:
                        rc, out = self.poll()
                    self.assertEqual((rc, out['status']), (1, 'BLOCKED'))
                    self.assertEqual(self.state.read_bytes(), before)

    def test_every_source_signature_and_identity_wakes(self):
        token = self.poll('--bootstrap')[1]['pending_fingerprint']
        for source in self.SOURCES:
            self.assertEqual(self.run_gate('--ack', token, '--expected-account', 'TestAccount')[0], 0)
            items = self.data['source_items'][source]
            items.append({'native_id': 'native-ID', 'signature': 'one'})
            token = self.poll()[1]['pending_fingerprint']
            self.assertIsNotNone(token)
            self.assertEqual(self.run_gate('--ack', token, '--expected-account', 'TestAccount')[0], 0)
            items[0]['signature'] = 'two'
            changed = self.poll()[1]['pending_fingerprint']
            self.assertIsNotNone(changed)
            self.assertNotEqual(token, changed)
            token = changed

    def test_bad_v2_state_and_account_do_not_reset(self):
        self.poll('--bootstrap')
        state = json.loads(self.state.read_text())
        for key, value in [('pending', 'not-a-token'), ('source_items', {}), ('pending_targets', ['x', 'x']),
                           ('account', 'bad/name'), ('conversations', {'buyer': {}})]:
            broken = dict(state)
            broken[key] = value
            self.state.write_text(json.dumps(broken))
            before = self.state.read_bytes()
            self.assertEqual(self.poll('--bootstrap')[1]['status'], 'BLOCKED')
            self.assertEqual(self.poll('--migrate')[1]['status'], 'BLOCKED')
            self.assertEqual(self.state.read_bytes(), before)
        self.state.write_text(json.dumps(state))
        before = self.state.read_bytes()
        self.data['account'] = 'Other'
        self.obs.write_text(json.dumps(self.data))
        self.assertEqual(self.run_gate('--observation', str(self.obs), '--expected-account', 'Other')[0], 1)
        self.assertEqual(self.state.read_bytes(), before)

    def test_rejects_malformed_fields_without_changing_state(self):
        self.poll('--bootstrap')
        before = self.state.read_bytes()
        cases = [
            ('request_count', True), ('request_count', -1), ('run_id', ''), ('observed_at', ''),
            ('request_signature', ''), ('full_scan_epoch', ''), ('monitored_usernames', ['A', 'a']),
            ('pending_targets', ['x', 'x']), ('pending_targets', [''] * 10001),
            ('source_items', {s: [] for s in self.SOURCES if s != 'notifications'}),
            ('coverage', {s: {'status': 'checked', 'complete': 1, 'context': s} for s in self.SOURCES}),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=str(value)[:30]):
                original = self.data[key]
                self.data[key] = value
                self.assertEqual(self.poll()[1]['status'], 'BLOCKED')
                self.assertEqual(self.state.read_bytes(), before)
                self.data[key] = original
        items = self.data['source_items']['known_dms']
        items.extend([{'native_id': 'A', 'signature': '1'}, {'native_id': 'A', 'signature': '2'}])
        self.assertEqual(self.poll()[1]['status'], 'BLOCKED')
        self.assertEqual(self.state.read_bytes(), before)
        items.clear()
        self.data['monitored_usernames'] = ['Buyer']
        self.data['conversations'] = [{'username': 'Buyer', 'signature': 's', 'ticket_related': True,
                                        'automation_allowed': True, 'control_state': 'human_owned'}]
        self.assertEqual(self.poll()[1]['status'], 'BLOCKED')
        self.assertEqual(self.state.read_bytes(), before)

    def test_malformed_version_cannot_downgrade_to_v1(self):
        self.data = {'schema_version': 2.0, 'status': 'ok', 'account': 'ChimeraElixir', 'request_count': 0,
                     'request_list_verified': True, 'inbox_verified': True,
                     'conversations': [], 'monitored_usernames': ['Buyer']}
        self.assertEqual(self.poll()[1]['status'], 'BLOCKED')
        self.assertFalse(self.state.exists())

    def test_old_ack_never_clears_repeated_state(self):
        first = self.poll('--bootstrap')[1]['pending_fingerprint']
        self.assertEqual(self.run_gate('--ack', first, '--expected-account', 'TestAccount')[0], 0)
        self.data['full_scan_epoch'] = 'epoch2'
        second = self.poll()[1]['pending_fingerprint']
        self.assertEqual(self.run_gate('--ack', second, '--expected-account', 'TestAccount')[0], 0)
        self.data['full_scan_epoch'] = 'epoch1'
        third = self.poll()[1]['pending_fingerprint']
        self.assertNotEqual(first, third)
        self.assertEqual(self.run_gate('--ack', first, '--expected-account', 'TestAccount')[0], 1)

    def test_migration_preserves_pending_and_unseen_evidence(self):
        legacy = {'status': 'ok', 'account': 'ChimeraElixir', 'request_count': 1,
                  'request_list_verified': True, 'inbox_verified': True,
                  'monitored_usernames': ['Buyer'], 'conversations': [
                      {'username': 'Buyer', 'signature': 'old', 'ticket_related': True, 'automation_allowed': False}]}
        self.obs.write_text(json.dumps(legacy))
        old = self.run_gate('--observation', str(self.obs))[1]['pending_fingerprint']
        self.data['account'] = 'ChimeraElixir'
        self.obs.write_text(json.dumps(self.data))
        args = ('--observation', str(self.obs), '--expected-account', 'ChimeraElixir')
        before = self.state.read_bytes()
        self.assertEqual(self.run_gate(*args)[1]['status'], 'BLOCKED')
        self.assertEqual(self.state.read_bytes(), before)
        migrated = self.run_gate(*args, '--migrate')[1]
        self.assertEqual(migrated['status'], 'OK')
        new = migrated['pending_fingerprint']
        self.assertNotEqual(old, new)
        self.assertEqual(json.loads(self.state.read_text())['conversations']['buyer'],
                         {'signature': 'old', 'ticket_related': True, 'automation_allowed': False, 'legacy_v1': True})
        self.assertEqual(self.run_gate('--ack', old, '--expected-account', 'ChimeraElixir')[0], 1)
        self.assertEqual(self.run_gate('--ack', new, '--expected-account', 'ChimeraElixir')[0], 0)
        self.assertEqual(self.run_gate(*args)[0], 0)
        self.assertEqual(json.loads(self.state.read_text())['conversations']['buyer']['legacy_v1'], True)
        self.data['monitored_usernames'] = ['Buyer']
        self.data['conversations'] = [{'username': 'Buyer', 'signature': 'new', 'ticket_related': True,
                                       'automation_allowed': True, 'control_state': 'bot_active'}]
        self.obs.write_text(json.dumps(self.data))
        released = self.run_gate(*args)
        self.assertEqual(released[0], 0)
        self.assertTrue(released[1]['wakeAgent'])
        self.assertEqual(json.loads(self.state.read_text())['conversations']['buyer'],
                         {'signature': 'new', 'ticket_related': True, 'automation_allowed': True,
                          'control_state': 'bot_active'})
        before = self.state.read_bytes()
        self.assertEqual(self.run_gate(*args, '--migrate')[0], 1)
        self.assertEqual(before, self.state.read_bytes())
        self.state.write_text('{broken')
        self.assertEqual(self.run_gate(*args, '--migrate')[0], 1)
        self.assertEqual(self.state.read_text(), '{broken')
        self.state.unlink()
        self.assertEqual(self.run_gate(*args, '--migrate')[0], 1)

    def test_ack_chain_account_epoch_and_backlog(self):
        self.data['pending_targets'] = ['target1']
        first = self.poll('--bootstrap')[1]['pending_fingerprint']
        self.data['pending_targets'] = []
        self.data['full_scan_epoch'] = 'epoch2'
        second = self.poll()[1]['pending_fingerprint']
        self.assertNotEqual(first, second)
        self.assertEqual(self.poll()[1]['pending_fingerprint'], second)
        before = self.state.read_bytes()
        self.assertEqual(self.run_gate('--ack', first, '--expected-account', 'TestAccount')[0], 1)
        self.assertEqual(self.run_gate('--ack', second, '--expected-account', 'Other')[0], 1)
        self.assertEqual(self.run_gate('--ack', second)[0], 1)
        self.assertEqual(before, self.state.read_bytes())
        self.assertEqual(self.run_gate('--ack', second, '--expected-account', 'TestAccount')[0], 0)
        self.assertEqual(json.loads(self.state.read_text())['pending_targets'], ['target1'])
        self.assertFalse(self.poll()[1]['wakeAgent'])

    def test_explicit_control_release_and_disappearance(self):
        self.data['monitored_usernames'] = ['Buyer']
        row = {'username': 'Buyer', 'signature': 'a', 'ticket_related': True,
               'automation_allowed': False, 'control_state': 'human_owned'}
        self.data['conversations'] = [row]
        first = self.poll('--bootstrap')[1]['pending_fingerprint']
        self.assertEqual(self.run_gate('--ack', first, '--expected-account', 'TestAccount')[0], 0)
        row['signature'] = 'incoming'
        incoming = self.poll()[1]['pending_fingerprint']
        self.assertIsNotNone(incoming)
        self.assertFalse(json.loads(self.state.read_text())['conversations']['buyer']['automation_allowed'])
        self.assertEqual(self.run_gate('--ack', incoming, '--expected-account', 'TestAccount')[0], 0)
        row.update(control_state='bot_active', automation_allowed=True)
        released = self.poll()[1]
        self.assertTrue(released['wakeAgent'])
        self.assertNotEqual(incoming, released['pending_fingerprint'])
        self.assertEqual(json.loads(self.state.read_text())['conversations']['buyer']['control_state'], 'bot_active')
        self.data['conversations'] = []
        self.poll()
        self.assertIn('buyer', json.loads(self.state.read_text())['conversations'])

    def test_coverage_and_malformed_data_preserve_state(self):
        self.poll('--bootstrap')
        before = self.state.read_bytes()
        for entry in ({'status': 'blocked', 'complete': False, 'context': 'known_dms'},
                      {'status': 'incomplete', 'complete': False, 'context': 'known_dms'},
                      {'status': 'checked', 'complete': True, 'context': 'wrong'}):
            original = self.data['coverage']['known_dms']
            self.data['coverage']['known_dms'] = entry
            self.assertEqual(self.poll()[1]['status'], 'BLOCKED')
            self.assertEqual(before, self.state.read_bytes())
            self.data['coverage']['known_dms'] = original
        self.data['schema_version'] = 2.0
        self.assertEqual(self.poll()[1]['status'], 'BLOCKED')
        self.assertEqual(before, self.state.read_bytes())
        self.data = {'status': 'ok', 'account': 'ChimeraElixir', 'request_count': 0,
                     'request_list_verified': True, 'inbox_verified': True,
                     'conversations': [], 'monitored_usernames': ['Buyer_1']}
        self.assertEqual(self.poll()[1]['status'], 'BLOCKED')
        self.assertEqual(before, self.state.read_bytes())

    def test_canonical_source_change_and_provenance(self):
        items = self.data['source_items']['additional_requests']
        items.extend([{'native_id': 'B', 'signature': 's'}, {'native_id': 'a', 'signature': 's'}])
        token = self.poll('--bootstrap')[1]['pending_fingerprint']
        self.assertEqual(self.run_gate('--ack', token, '--expected-account', 'TestAccount')[0], 0)
        items.reverse()
        self.data.update(run_id='other', observed_at='later')
        self.assertFalse(self.poll()[1]['wakeAgent'])
        items[0]['native_id'] = 'new'
        changed = self.poll()[1]
        self.assertTrue(changed['wakeAgent'])
        self.assertNotEqual(changed['pending_fingerprint'], token)

    def test_v2_bootstrap_requires_trusted_account_and_explicit_flag(self):
        self.assertEqual(self.poll()[1]['status'], 'BLOCKED')
        self.assertFalse(self.state.exists())
        self.assertEqual(self.poll('--bootstrap')[1]['status'], 'OK')
        before = self.state.read_bytes()
        self.assertEqual(self.poll('--bootstrap')[1]['status'], 'BLOCKED')
        self.data['account'] = 'AnotherAccount'
        self.assertEqual(self.poll()[1]['status'], 'BLOCKED')
        self.assertEqual(self.state.read_bytes(), before)


    @contextlib.contextmanager
    def child(self, args, phase):
        ctx = multiprocessing.get_context('fork')
        reached = ctx.Event()
        release_reader, release_writer = ctx.Pipe(duplex=False)
        reader, writer = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=gate_child, args=(
            ['--state', str(self.state), '--expected-account', 'TestAccount', *args],
            phase, reached, release_reader, writer))
        proc.start()
        writer.close()
        release_reader.close()
        try:
            yield proc, reached, release_writer, reader
        finally:
            if proc.is_alive():
                proc.terminate()
            proc.join(5)
            if proc.is_alive():
                proc.kill()
                proc.join(5)
            reader.close()
            release_writer.close()
            self.assertFalse(proc.is_alive(), 'test child did not exit')

    def child_result(self, proc, reader):
        self.assertTrue(reader.poll(5), 'child result watchdog expired')
        result = reader.recv()
        proc.join(5)
        self.assertEqual(proc.exitcode, 0)
        return result

    def test_observer_crash_before_and_after_replace_restart(self):
        for phase in ('before', 'after'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as root:
                self.root = Path(root)
                self.state, self.obs = self.root / 'state.json', self.root / 'observation.json'
                old = self.poll('--bootstrap')[1]['pending_fingerprint']
                before = self.state.read_bytes()
                self.data['full_scan_epoch'] = 'new-epoch'
                self.obs.write_text(json.dumps(self.data))
                with self.child(['--observation', str(self.obs)], phase) as (proc, reached, release, reader):
                    self.assertTrue(reached.wait(5), 'replace boundary watchdog expired')
                    proc.kill()
                    proc.join(5)
                    self.assertEqual(proc.exitcode, -signal.SIGKILL)
                    self.assertTrue(reader.poll(5))
                    with self.assertRaises(EOFError):
                        reader.recv()
                if phase == 'before':
                    self.assertEqual(self.state.read_bytes(), before)
                    self.assertEqual(json.loads(before)['pending'], old)
                    self.assertTrue(list(self.root.glob('.inbox-gate-*')))
                else:
                    committed = self.state.read_bytes()
                    new = json.loads(committed)['pending']
                    self.assertNotEqual(new, old)
                    self.assertEqual(json.loads(committed)['full_scan_epoch'], 'new-epoch')
                rc, out = self.poll()
                self.assertEqual((rc, out['status'], out['wakeAgent']), (0, 'OK', True))
                new = out['pending_fingerprint']
                self.assertNotEqual(new, old)
                if phase == 'after':
                    self.assertEqual(self.state.read_bytes(), committed)
                    self.assertEqual(new, json.loads(committed)['pending'])
                stable = self.state.read_bytes()
                self.assertEqual(self.run_gate('--ack', old, '--expected-account', 'TestAccount')[0], 1)
                self.assertEqual(self.state.read_bytes(), stable)
                self.data['full_scan_epoch'] = 'epoch1'

    def test_ack_crash_before_and_after_replace_restart(self):
        for phase in ('before', 'after'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as root:
                self.root = Path(root)
                self.state, self.obs = self.root / 'state.json', self.root / 'observation.json'
                token = self.poll('--bootstrap')[1]['pending_fingerprint']
                before = self.state.read_bytes()
                with self.child(['--ack', token], phase) as (proc, reached, release, reader):
                    self.assertTrue(reached.wait(5), 'ACK replace boundary watchdog expired')
                    proc.kill()
                    proc.join(5)
                    self.assertEqual(proc.exitcode, -signal.SIGKILL)
                if phase == 'before':
                    self.assertEqual(self.state.read_bytes(), before)
                    self.assertEqual(json.loads(self.state.read_bytes())['pending'], token)
                    self.assertEqual(self.run_gate('--ack', token, '--expected-account', 'TestAccount')[0], 0)
                else:
                    self.assertIsNone(json.loads(self.state.read_bytes())['pending'])
                rc, out = self.poll()
                self.assertEqual((rc, out['status'], out['wakeAgent'], out['pending_fingerprint']),
                                 (0, 'OK', False, None))

    def test_replace_failure_preserves_state_and_cleans_staging(self):
        token = self.poll('--bootstrap')[1]['pending_fingerprint']
        before = self.state.read_bytes()
        self.data['full_scan_epoch'] = 'new-epoch'
        self.obs.write_text(json.dumps(self.data))
        for args in (['--observation', str(self.obs)], ['--ack', token]):
            with self.subTest(args=args), self.child(args, 'fail') as (proc, reached, release, reader):
                rc, out = self.child_result(proc, reader)
                self.assertEqual((rc, out['status'], out['wakeAgent'], out['pending_fingerprint']),
                                 (1, 'BLOCKED', False, None))
                self.assertEqual(self.state.read_bytes(), before)
                self.assertEqual(json.loads(self.state.read_bytes())['pending'], token)
                self.assertEqual(list(self.root.glob('.inbox-gate-*')), [])
        self.data['full_scan_epoch'] = 'epoch1'
        rc, out = self.poll()
        self.assertEqual((rc, out['status'], out['pending_fingerprint']), (0, 'OK', token))
        self.assertEqual(self.state.read_bytes(), before)

    def test_new_observation_lock_prevents_stale_ack(self):
        old = self.poll('--bootstrap')[1]['pending_fingerprint']
        self.data['full_scan_epoch'] = 'new-epoch'
        self.obs.write_text(json.dumps(self.data))
        with self.child(['--observation', str(self.obs)], 'after') as (observer, saved, release, obs_pipe):
            self.assertTrue(saved.wait(5), 'observer save watchdog expired')
            committed = self.state.read_bytes()
            new = json.loads(committed)['pending']
            self.assertNotEqual(old, new)
            with self.child(['--ack', old], 'contended') as (ack, blocked, unused, ack_pipe):
                self.assertTrue(blocked.wait(5), 'ACK lock contention watchdog expired')
                self.assertEqual(self.state.read_bytes(), committed)
                release.send(None)
                obs_rc, obs_out = self.child_result(observer, obs_pipe)
                ack_rc, ack_out = self.child_result(ack, ack_pipe)
                self.assertEqual((obs_rc, obs_out['status'], obs_out['pending_fingerprint']), (0, 'OK', new))
                self.assertEqual((ack_rc, ack_out['status'], ack_out['wakeAgent']), (1, 'BLOCKED', False))
                self.assertEqual(self.state.read_bytes(), committed)
                self.assertEqual(json.loads(self.state.read_bytes())['pending'], new)


if __name__ == '__main__':
    unittest.main()
