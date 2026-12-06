"""Synthetic collector checks; no account, browser, or private data is used."""
import base64
import contextlib
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import inbox_collect
import inbox_gate


def account_proof():
    return {'host_found': True, 'header_owned': True, 'host_tag': 'rpl-dropdown',
            'profile_controls': 1, 'visible_profile_controls': 1,
            'expected_profile_matches': 1, 'visible_expected_profile_matches': 1}


def native_response(command, data):
    """Give synthetic success fixtures the verified native metadata."""
    tail = command[5:]
    if tail[:2] in (['tab', 'list'], ['get', 'url']) or tail[:1] in (['navigate'], ['find']):
        data['lifecycle'] = {}
        if tail[:1] == ['navigate']:
            data.update(targetId='synthetic-tab', title='synthetic', url=tail[1])
        elif tail[:1] == ['find']:
            data['clicked'] = 'synthetic control'
    return subprocess.CompletedProcess(command, 0, json.dumps({'success': True, 'data': data}), '')


def synthetic_row_runner(href, html):
    url = 'https://www.reddit.com/chat/requests'
    def runner(command, **kwargs):
        tail = command[5:]
        if tail[:2] == ['tab', 'list']:
            data = {'tabs': [{'targetId': 't', 'url': url, 'active': True}]}
        elif tail[:2] == ['get', 'url']:
            data = {'url': url}
        elif tail[:2] == ['get', 'attr']:
            data = {'value': href}
        elif tail[:2] == ['get', 'html']:
            data = {'html': html}
        else:
            raise AssertionError(f'unexpected synthetic command: {tail}')
        return native_response(command, data)
    return runner


NO_REQUESTS = {'empty': {'role': 'heading', 'name': 'No requests yet'}}


POST_A = 'https://www.reddit.com/r/synthetic/comments/abc123/selling_tickets/'
POST_B = 'https://www.reddit.com/r/other/comments/def456/selling_tickets/'
MEGA = 'https://www.reddit.com/r/mega/comments/ghi789/comment/ownc1d/'


def comment(cid, author='Buyer_9', parent='t3_abc123', depth='0'):
    return {'id': 't1_' + cid, 'author': author, 'parent': parent, 'depth': depth}


def page(*comments, more=False, post=True):
    return {'post': post, 'comments': list(comments), 'more': more}


def ui_runner(snaps, requests=NO_REQUESTS, pages=None, preview='hi'):
    """Synthetic native runner: each requests-page snapshot serves the next DM-name list (last one repeats)."""
    st = {'url': 'https://www.reddit.com/chat/', 'n': 0, 'names': {}, 'calls': []}
    def runner(command, **kwargs):
        tail = command[5:]
        st['calls'].append(tail)
        if tail[:2] == ['tab', 'list']:
            data = {'tabs': [{'targetId': 'synthetic-tab', 'url': st['url'], 'active': True}]}
        elif tail[:2] == ['get', 'url']:
            data = {'url': st['url']}
        elif tail[0] == 'navigate':
            runner.timeouts.append((tail[1], kwargs.get('timeout')))
            st['url'] = tail[1]; data = {}
        elif tail[:2] == ['eval', '-b']:
            data = {'result': pages[st['url']] if pages and st['url'] in pages else account_proof()}
        elif tail[0] == 'snapshot':
            names = snaps[min(st['n'], len(snaps) - 1)]
            st['n'] += 1
            refs = {}
            for i, name in enumerate(names):
                ref = f'dm{st["n"]}_{i}'
                refs[ref] = {'role': 'link', 'name': 'Direct chat with ' + name}
                st['names'][ref] = name.lower()
            data = {'snapshot': '', 'refs': {**refs, **requests}}
        elif tail[:2] == ['get', 'attr']:
            data = {'value': '/chat/room/' + st['names'][tail[2][1:]]}
        elif tail[:2] == ['get', 'html']:
            data = {'html': f'<rs-room-icon room="{st["names"][tail[2][1:]]}"></rs-room-icon><span class="last-message">{preview}</span>'}
        else:
            data = {}  # find, scrollintoview
        return native_response(command, data)
    runner.timeouts = []
    return runner, st['calls']


class InboxCollectTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(inbox_collect, '_sleep')
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_native_relative_room_href_preserves_row_and_signature(self):
        href = '/room/%21synthetic%3Areddit.com'
        html = '<rs-room-icon room="!synthetic:reddit.com"></rs-room-icon><span class="last-message">  synthetic <b>preview</b> </span><span class="last-message-time"> now </span><span class="badges"> 1 </span>'
        row = inbox_collect._dm_row('s', 't', 'https://www.reddit.com/chat/requests', 'e1', synthetic_row_runner(href, html))
        expected = {'href': href, 'room': '!synthetic:reddit.com', 'preview': '  synthetic preview ', 'time': ' now ', 'badges': ' 1 '}
        self.assertEqual(row, expected)
        self.assertEqual(inbox_collect.collect_conversation_signature(row), inbox_collect.digest(expected))

    def test_valid_room_href_identity_controls(self):
        for href, room in [('/chat/room/%21synthetic%3Areddit.com', '!synthetic:reddit.com'),
                           ('/room/!synthetic:reddit.com', '!synthetic:reddit.com'),
                           ('/room/%21SynThetic%3areddit.com', '!SynThetic:reddit.com'),
                           ('/chat/room/SynThetic', 'SynThetic')]:
            with self.subTest(href=href):
                html = f'<rs-room-icon room="{room}"></rs-room-icon>'
                row = inbox_collect._dm_row('s', 't', 'https://www.reddit.com/chat/requests', 'e1', synthetic_row_runner(href, html))
                self.assertEqual(row, {'href': href, 'room': room, 'preview': '', 'time': '', 'badges': ''})

    def test_invalid_room_href_identity_controls(self):
        cases = [
            ('/room/Synthetic', '<rs-room-icon room="synthetic"></rs-room-icon>'),
            ('/chat/room/synthetic', '<rs-room-icon room="other"></rs-room-icon>'),
            ('/room/synthetic', ''),
            ('/room/synthetic', '<rs-room-icon room="synthetic"></rs-room-icon><rs-room-icon room="synthetic"></rs-room-icon>'),
            ('/room/synthetic', '<rs-room-icon></rs-room-icon>'),
        ]
        bad_pairs = [('/room/', 'synthetic'), ('https://www.reddit.com/room/synthetic', 'synthetic'),
                     ('//www.reddit.com/room/synthetic', 'synthetic'), ('/other/room/synthetic', 'synthetic'),
                     ('/room/synthetic/extra', 'synthetic/extra'), ('/room/synthetic\\extra', 'synthetic\\extra'),
                     ('/room/synthetic?x', 'synthetic?x'), ('/room/synthetic#x', 'synthetic#x'),
                     ('/room/%GG', '%GG'), ('/room/synthetic%', 'synthetic%'), ('/room/%FF', 'synthetic'),
                     ('/room/\ud800', '\ud800'), ('/room/synthetic%20id', 'synthetic id'),
                     ('/room/synthetic%09id', 'synthetic\tid'), ('/room/synthetic%00id', 'synthetic\x00id'),
                     ('/room/synthetic%7Fid', 'synthetic\x7fid'), ('/room/synthetic%C2%A0id', 'synthetic\u00a0id')]
        cases.extend((href, f'<rs-room-icon room="{room}"></rs-room-icon>') for href, room in bad_pairs)
        for href, html in cases:
            with self.subTest(href=href, html=html), self.assertRaisesRegex(ValueError, '^invalid_buyer_row$'):
                inbox_collect._dm_row('s', 't', 'https://www.reddit.com/chat/requests', 'e1', synthetic_row_runner(href, html))

    def test_conversation_signature_matches_legacy_five_field_payload(self):
        row = {'username': 'Buyer_1', 'href': '/chat/room', 'room': 'synthetic-room', 'preview': 'synthetic preview', 'time': 'now', 'badges': ''}
        legacy = inbox_collect.digest({key: row[key] for key in ('href', 'room', 'preview', 'time', 'badges')})
        self.assertEqual(inbox_collect.collect_conversation_signature(row), legacy)

    def test_legacy_hash_preserves_extracted_whitespace(self):
        url = 'https://www.reddit.com/chat/requests'
        def runner(command, **kwargs):
            tail = command[5:]
            data = ({'tabs': [{'targetId': 't', 'url': url, 'active': True}]} if tail[:2] == ['tab', 'list'] else
                    {'url': url} if tail[:2] == ['get', 'url'] else
                    {'value': '/chat/room/synthetic'} if tail[:2] == ['get', 'attr'] else
                    {'html': '<rs-room-icon room="synthetic"></rs-room-icon><span class="last-message">  hello <b>world</b> </span><span class="last-message-time"> now </span><span class="badges"> 1 </span>'})
            return native_response(command, data)
        row = inbox_collect._dm_row('s', 't', url, 'e1', runner)
        legacy = {'href': '/chat/room/synthetic', 'room': 'synthetic', 'preview': '  hello world ', 'time': ' now ', 'badges': ' 1 '}
        self.assertEqual(inbox_collect.collect_conversation_signature(row), inbox_collect.digest(legacy))

    def test_digest_is_stable_and_preview_sensitive(self):
        self.assertEqual(inbox_collect.digest({'b': 2, 'a': 1}), inbox_collect.digest({'a': 1, 'b': 2}))
        self.assertNotEqual(inbox_collect.digest({'preview': 'one'}), inbox_collect.digest({'preview': 'two'}))

    def test_agent_browser_uses_session_argument_array_and_timeout(self):
        calls = []
        def runner(command, **kwargs):
            calls.append((command, kwargs))
            return inbox_collect.subprocess.CompletedProcess(command, 0, '{"success":true,"data":{"ok":true}}', '')
        result = inbox_collect.agent_browser('synthetic-session', 'snapshot', runner=runner, timeout=3)
        self.assertEqual(result, {'success': True, 'data': {'ok': True}})
        self.assertEqual(calls[0][0], ['agent-browser', '--session', 'synthetic-session', '--pin-tab', '--json', 'snapshot'])
        self.assertEqual(calls[0][1]['timeout'], 3)
        self.assertNotIn('shell', calls[0][1])

    def test_agent_browser_accepts_null_error_for_typed_native_payloads(self):
        cases = [(['tab', 'list'], {'lifecycle': {}, 'tabs': [{'targetId': 't', 'url': '/', 'active': True}]}),
                 (['get', 'url'], {'lifecycle': {}, 'url': '/'})]
        for args, data in cases:
            with self.subTest(args=args):
                response = {'success': True, 'error': None, 'data': data}
                def runner(command, **kwargs):
                    return subprocess.CompletedProcess(command, 0, json.dumps(response), '')
                try:
                    actual = inbox_collect.agent_browser('s', *args, runner=runner)
                    error = None
                except ValueError as exc:
                    actual, error = None, str(exc)
                self.assertIsNone(error, f'valid native response rejected: {error}')
                self.assertEqual(actual, response)

    def test_agent_browser_rejects_non_null_errors_even_if_falsey(self):
        for error in (False, 0, '', {}, [], 'failure'):
            with self.subTest(error=error):
                def runner(command, **kwargs):
                    return subprocess.CompletedProcess(command, 0, json.dumps({'success': True, 'error': error, 'data': {'lifecycle': {}, 'url': '/'}}), '')
                with self.assertRaisesRegex(ValueError, '^agent_browser_failed$'):
                    inbox_collect.agent_browser('s', 'get', 'url', runner=runner)

    def test_null_error_does_not_relax_success_or_payload_types(self):
        cases = [({'error': None, 'data': {'lifecycle': {}, 'url': '/'}}, 'invalid_agent_browser_json'),
                 *[({'success': value, 'error': None, 'data': {'lifecycle': {}, 'url': '/'}}, reason)
                   for value, reason in [(False, 'agent_browser_failed'), (None, 'invalid_agent_browser_json'),
                                         (1, 'invalid_agent_browser_json'), ('true', 'invalid_agent_browser_json')]],
                 *[({'success': True, 'error': None, 'data': data}, 'invalid_agent_browser_json')
                   for data in (None, {'lifecycle': [], 'url': '/'}, {'lifecycle': {}, 'url': None})]]
        for response, reason in cases:
            with self.subTest(response=response):
                def runner(command, **kwargs):
                    return subprocess.CompletedProcess(command, 0, json.dumps(response), '')
                with self.assertRaisesRegex(ValueError, f'^{reason}$'):
                    inbox_collect.agent_browser('s', 'get', 'url', runner=runner)

    def test_agent_browser_rejects_exit_zero_error_envelope(self):
        def runner(command, **kwargs):
            return inbox_collect.subprocess.CompletedProcess(command, 0, '{"success":false,"error":"synthetic"}', '')
        with self.assertRaisesRegex(ValueError, 'agent_browser_failed'):
            inbox_collect.agent_browser('synthetic-session', 'tab', 'list', runner=runner)

    def test_agent_browser_rejects_non_boolean_success(self):
        for value in (None, 1, 'true', [], {}):
            with self.subTest(value=value):
                def runner(command, **kwargs):
                    return subprocess.CompletedProcess(command, 0, json.dumps({'success': value, 'data': {}}), '')
                with self.assertRaisesRegex(ValueError, 'invalid_agent_browser_json'):
                    inbox_collect.agent_browser('synthetic-session', 'tab', 'list', runner=runner)

    def test_used_command_envelopes_reject_wrong_types(self):
        cases = [(['navigate', 'https://www.reddit.com/'], None),
                 (['navigate', 'https://www.reddit.com/'], {'targetId': 1, 'title': '', 'url': 'https://www.reddit.com/', 'lifecycle': {}}),
                 (['find', 'role', 'button', 'click'], {'clicked': True, 'lifecycle': {}}),
                 (['tab', 'list', '--json'], {'tabs': [{'targetId': 't', 'url': '/', 'active': 1}], 'lifecycle': {}}),
                 (['get', 'url'], {'url': None, 'lifecycle': {}}),
                 (['get', 'url'], {'result': {'url': 'https://www.reddit.com/'}})]
        for args, data in cases:
            with self.subTest(args=args, data=data):
                def runner(command, **kwargs):
                    return subprocess.CompletedProcess(command, 0, json.dumps({'success': True, 'data': data}), '')
                with self.assertRaisesRegex(ValueError, 'invalid_agent_browser_json'):
                    inbox_collect.agent_browser('s', *args, runner=runner)

    def test_eval_requires_documented_result_field(self):
        def runner(command, **kwargs):
            tail = command[5:]
            if tail[:2] == ['tab', 'list']:
                data = {'tabs': [{'targetId': 'synthetic-tab', 'url': 'https://www.reddit.com/', 'active': True}]}
            elif tail[:2] == ['get', 'url']:
                data = {'url': 'https://www.reddit.com/'}
            else:
                data = {'unexpected': 'synthetic'}
            return native_response(command, data)
        with self.assertRaisesRegex(ValueError, 'invalid_agent_browser_json'):
            inbox_collect._eval('synthetic-session', 'synthetic-tab', 'https://www.reddit.com/', '1', runner)

    def test_agent_browser_rejects_malformed_json(self):
        def runner(command, **kwargs):
            return inbox_collect.subprocess.CompletedProcess(command, 0, 'not json', '')
        with self.assertRaisesRegex(ValueError, 'invalid_agent_browser_json'):
            inbox_collect.agent_browser('synthetic-session', 'tab', 'list', runner=runner)

    def test_agent_browser_timeout_is_bounded_and_blocked(self):
        def runner(command, **kwargs):
            raise inbox_collect.subprocess.TimeoutExpired(command, kwargs['timeout'])
        with self.assertRaisesRegex(ValueError, 'agent_browser_timeout'):
            inbox_collect.agent_browser('synthetic-session', 'tab', 'list', runner=runner, timeout=2)

    def test_cli_accepts_config_argument_without_browser_use_environment(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config = {'session': 'synthetic-session', 'target_id': 'synthetic-tab', 'expected_account': 'ChimeraElixir', 'database': str(root / 'missing.sqlite3'), 'output': str(root / 'observation.json')}
            config_path = root / 'collector-config.json'
            config_path.write_text(json.dumps(config))
            result = subprocess.run([sys.executable, str(Path(inbox_collect.__file__)), '--config', str(config_path)], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['status'], 'blocked')
            self.assertTrue((root / 'observation.json').exists())
            self.assertFalse((root / 'missing.sqlite3').exists())

    def _database(self, root, extra=()):
        from buyer_context import open_db
        db = root / 'synthetic.sqlite3'
        with open_db(db, allow_create=True) as con:
            con.execute("INSERT INTO buyers(canonical_username, display_username, control_state, control_updated_at, created_at, updated_at) VALUES ('buyer_1', 'Buyer_1', 'bot_active', '', '', '')")
            con.execute("INSERT INTO sources(buyer_id, source_kind, provenance, first_seen_at) VALUES (1, 'dm_room', 'synthetic', '')")
            for buyer_id, name in enumerate(extra, 2):
                con.execute("INSERT INTO buyers(canonical_username, display_username, control_state, control_updated_at, created_at, updated_at) VALUES (?, ?, 'bot_active', '', '', '')", (name.lower(), name))
                con.execute("INSERT INTO sources(buyer_id, source_kind, provenance, first_seen_at) VALUES (?, 'dm_room', 'synthetic', '')", (buyer_id,))
        return db

    def test_tab_binding_mismatch_blocks_before_navigation(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            db = self._database(root)
            calls = []
            def runner(command, **kwargs):
                calls.append(command)
                return native_response(command, {'tabs': [{'targetId': 'other-tab', 'url': 'https://www.reddit.com/chat/', 'active': True}]})
            result = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 'synthetic-session', 'expected_account': 'ChimeraElixir', 'database': str(db)}, runner=runner)
            self.assertEqual(result['reason'], 'tab_mismatch')
            self.assertEqual(len(calls), 1)
            self.assertNotIn('preview', json.dumps(result))

    def test_redirect_after_navigation_blocks_before_page_read(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            db = self._database(root)
            current_url = 'https://www.reddit.com/chat/'
            commands = []
            def runner(command, **kwargs):
                nonlocal current_url
                commands.append(command)
                tail = command[5:]
                if tail[:3] == ['tab', 'list', '--json']:
                    payload = {'tabs': [{'targetId': 'synthetic-tab', 'url': current_url, 'active': True}]}
                elif tail[:2] == ['get', 'url']:
                    payload = {'url': current_url}
                elif tail and tail[0] == 'navigate':
                    current_url = 'https://www.reddit.com/login/'
                    payload = {}
                elif tail[:2] == ['eval', '-b']:
                    self.fail('page read must not happen after redirect')
                else:
                    payload = {}
                return native_response(command, payload)
            result = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 'synthetic-session', 'expected_account': 'ChimeraElixir', 'database': str(db)}, runner=runner)
            self.assertEqual(result['status'], 'blocked')
            self.assertIn(result.get('reason'), {'unexpected_location', 'tab_mismatch'})
            self.assertTrue(all('--pin-tab' in command for command in commands))
            self.assertFalse(any(command[4:6] == ['eval', '-b'] for command in commands))

    def test_target_guard_allows_other_tab_at_same_url(self):
        url = 'https://www.reddit.com/chat/'
        def runner(command, **kwargs):
            payload = {'tabs': [{'targetId': 'synthetic-tab', 'url': url, 'active': True},
                                {'targetId': 'other-synthetic-tab', 'url': url, 'active': False}]} if command[5:7] == ['tab', 'list'] else {'url': url}
            return native_response(command, payload)
        inbox_collect._target_guard('synthetic-session', 'synthetic-tab', url, runner)

    def test_navigate_load_state_timeout_is_accepted_only_when_the_tab_really_moved(self):
        # live: agent-browser reports "Timed out after 25000ms waiting for load state 'load'" on heavy pages yet the URL changed
        start, dest = 'https://www.reddit.com/chat/requests', 'https://www.reddit.com/r/x/comments/a1/s/'
        for moves, expect in [(True, None), (False, 'agent_browser_failed')]:
            with self.subTest(moves=moves):
                here = start
                def runner(command, **kwargs):
                    nonlocal here
                    tail = command[5:]
                    if tail[:1] == ['navigate']:
                        here = dest if moves else here
                        return subprocess.CompletedProcess(command, 0, json.dumps({'success': False, 'error': "Timed out after 25000ms waiting for load state 'load'", 'data': None}), '')
                    payload = {'tabs': [{'targetId': 'synthetic-tab', 'url': here, 'active': True}]} if tail[:2] == ['tab', 'list'] else {'url': here}
                    return native_response(command, payload)
                if expect:
                    with self.assertRaisesRegex(ValueError, expect):
                        inbox_collect._navigate('s', 'synthetic-tab', start, dest, runner, timeout=40)
                else:
                    inbox_collect._navigate('s', 'synthetic-tab', start, dest, runner, timeout=40)

    def test_navigate_load_state_fallback_never_accepts_a_same_url_navigation(self):
        # same URL: the guard passes trivially, so a failed load must not be mistaken for a fresh page
        url = 'https://www.reddit.com/'
        def runner(command, **kwargs):
            tail = command[5:]
            if tail[:1] == ['navigate']:
                return subprocess.CompletedProcess(command, 0, json.dumps({'success': False, 'error': "Timed out waiting for load state 'load'", 'data': None}), '')
            payload = {'tabs': [{'targetId': 'synthetic-tab', 'url': url, 'active': True}]} if tail[:2] == ['tab', 'list'] else {'url': url}
            return native_response(command, payload)
        with self.assertRaisesRegex(ValueError, 'agent_browser_failed'):
            inbox_collect._navigate('s', 'synthetic-tab', url, url, runner, timeout=40)

    def test_target_guard_rejects_wrong_active_tab(self):
        url = 'https://www.reddit.com/chat/'
        def runner(command, **kwargs):
            payload = {'tabs': [{'targetId': 'synthetic-tab', 'url': url, 'active': False},
                                {'targetId': 'other-synthetic-tab', 'url': 'https://www.reddit.com/', 'active': True}]} if command[5:7] == ['tab', 'list'] else {'url': url}
            return native_response(command, payload)
        with self.assertRaisesRegex(ValueError, 'tab_mismatch'):
            inbox_collect._target_guard('synthetic-session', 'synthetic-tab', url, runner)

    def test_account_click_timeout_gets_the_second_attempt(self):
        # live: the user-menu button can miss agent-browser's 15 s budget on a slow home page
        with tempfile.TemporaryDirectory() as d:
            db = self._database(Path(d))
            runner, _ = ui_runner([[]])
            finds = []
            def slow_first_click(command, **kwargs):
                if command[5:6] == ['find']:
                    finds.append(command)
                    if len(finds) == 1:
                        raise subprocess.TimeoutExpired(command, kwargs.get('timeout'))
                return runner(command, **kwargs)
            result = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 'synthetic-session', 'expected_account': 'ChimeraElixir', 'database': str(db)}, runner=slow_first_click)
            self.assertEqual(result.get('account'), 'ChimeraElixir')
            self.assertEqual(len(finds), 2)

    def test_account_proof_retries_one_click_when_the_menu_did_not_open(self):
        # live: a click that lands before header hydration leaves the profile link present but hidden
        with tempfile.TemporaryDirectory() as d:
            db = self._database(Path(d))
            runner, _ = ui_runner([[]])
            inner, proofs, finds = runner, [{**account_proof(), 'visible_profile_controls': 0, 'visible_expected_profile_matches': 0}], []
            def flaky(command, **kwargs):
                if command[5:6] == ['find']:
                    finds.append(command)
                if command[5:7] == ['eval', '-b'] and proofs:
                    return native_response(command, {'result': proofs.pop()})
                return inner(command, **kwargs)
            result = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 'synthetic-session', 'expected_account': 'ChimeraElixir', 'database': str(db)}, runner=flaky)
            self.assertEqual(result.get('account'), 'ChimeraElixir')
            self.assertNotEqual(result.get('reason'), 'account_mismatch')
            self.assertEqual(len(finds), 2)

    def test_account_mismatch_blocks_without_exposing_page_text(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            db = self._database(root)
            calls = []
            current_url = 'https://www.reddit.com/chat/'
            def runner(command, **kwargs):
                nonlocal current_url
                calls.append(command)
                if command[-2:] == ['list', '--json']:
                    payload = {'tabs': [{'targetId': 'synthetic-tab', 'url': current_url, 'active': True}]}
                elif command[-2:] == ['get', 'url']:
                    payload = {'url': current_url}
                elif command[5:6] == ['navigate']:
                    current_url = command[6]
                    payload = {}
                elif command[5:7] == ['eval', '-b']:
                    payload = {'result': {**account_proof(), 'expected_profile_matches': 0, 'visible_expected_profile_matches': 0}}
                elif command[5:6] == ['snapshot']:
                    payload = {'snapshot': '', 'refs': {'trap': {'role': 'link', 'name': 'View Profile u/ChimeraElixir'}}}
                else:
                    payload = {}
                return native_response(command, payload)
            result = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 'synthetic-session', 'expected_account': 'ChimeraElixir', 'database': str(db)}, runner=runner)
            self.assertEqual(result['reason'], 'account_mismatch')
            self.assertFalse(result['inbox_verified'])
            self.assertNotIn('unrelated page text', json.dumps(result))

    def test_associated_dropdown_proof_advances_real_collect(self):
        with tempfile.TemporaryDirectory() as d:
            db = self._database(Path(d))
            url = 'https://www.reddit.com/chat/'
            calls = []
            proof = {'host_found': True, 'header_owned': True, 'host_tag': 'rpl-dropdown',
                     'profile_controls': 1, 'visible_profile_controls': 1,
                     'expected_profile_matches': 1, 'visible_expected_profile_matches': 1}
            def runner(command, **kwargs):
                nonlocal url
                tail = command[5:]
                calls.append(tail)
                if tail[:2] == ['tab', 'list']:
                    data = {'tabs': [{'targetId': 'synthetic-tab', 'url': url, 'active': True}]}
                elif tail[:2] == ['get', 'url']:
                    data = {'url': url}
                elif tail[0] == 'navigate':
                    url = tail[1]; data = {}
                elif tail[0] == 'snapshot' and '-s' in tail:
                    return subprocess.CompletedProcess(command, 1, json.dumps({'success': False, 'error': 'no node found'}), '')
                elif tail[:2] == ['eval', '-b']:
                    data = {'result': proof}
                elif tail[0] == 'snapshot':
                    # CONTRACT CHANGE: requests are verified before DM coverage, so serve a verified-empty requests pane.
                    data = {'snapshot': '', 'refs': NO_REQUESTS}
                else:
                    data = {}
                return native_response(command, data)
            result = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 's', 'expected_account': 'ChimeraElixir', 'database': str(db)}, runner=runner)
            self.assertEqual(result['account'], 'ChimeraElixir', result)
            self.assertFalse(any('-s' in call for call in calls))
            self.assertEqual(result['reason'], 'incomplete_known_dm_coverage')

    def test_invalid_dropdown_proofs_block_before_requests(self):
        valid = account_proof()
        cases = [None, {}, {**valid, 'host_found': False}, {**valid, 'host_found': 'true'},
                 {**valid, 'header_owned': False}, {**valid, 'header_owned': 'true'},
                 {**valid, 'host_tag': 'other'}]
        for key in ('profile_controls', 'visible_profile_controls', 'expected_profile_matches', 'visible_expected_profile_matches'):
            cases.extend([{k: v for k, v in valid.items() if k != key},
                          *[{**valid, key: value} for value in (0, 2, True, '1', None)]])
        for proof in cases:
            with self.subTest(proof=proof), tempfile.TemporaryDirectory() as d:
                db = self._database(Path(d))
                url = 'https://www.reddit.com/chat/'
                calls = []
                def runner(command, **kwargs):
                    nonlocal url
                    tail = command[5:]; calls.append(tail)
                    if tail[:2] == ['tab', 'list']:
                        data = {'tabs': [{'targetId': 'synthetic-tab', 'url': url, 'active': True}]}
                    elif tail[:2] == ['get', 'url']:
                        data = {'url': url}
                    elif tail[0] == 'navigate':
                        url = tail[1]; data = {}
                    elif tail[:2] == ['eval', '-b']:
                        data = {'result': proof}
                    else:
                        data = {}
                    return native_response(command, data)
                result = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 's', 'expected_account': 'ChimeraElixir', 'database': str(db)}, runner=runner)
                self.assertEqual(result['reason'], 'account_mismatch')
                self.assertIsNone(result['account'])
                self.assertFalse(result['inbox_verified'])
                self.assertFalse(any(c[0] == 'snapshot' or (c[0] == 'navigate' and '/chat/requests' in c[1]) for c in calls))

    def test_listing_drawer_scope_balanced_requests_ok(self):
        with tempfile.TemporaryDirectory() as d:
            db = self._database(Path(d))
            url = 'https://www.reddit.com/r/synthetic/comments/abc/example/'
            calls = []
            def runner(command, **kwargs):
                nonlocal url
                tail = command[5:]
                calls.append(tail)
                if tail[:2] == ['tab', 'list']:
                    data = {'tabs': [{'targetId': 'synthetic-tab', 'url': url, 'active': True}, {'targetId': 'other', 'url': url, 'active': False}]}
                elif tail[:2] == ['get', 'url']:
                    data = {'url': url}
                elif tail[0] == 'navigate':
                    url = tail[1]; data = {}
                elif tail[:2] == ['eval', '-b']:
                    data = {'result': account_proof()}
                elif tail[0] == 'snapshot':
                    if '-s' in tail:
                        data = {'snapshot': '', 'refs': {'profile': {'role': 'link', 'name': 'User Avatar for u/ChimeraElixir View Profile u/ChimeraElixir'}}}
                    else:
                        data = {'snapshot': '', 'refs': {'row': {'role': 'link', 'name': 'Direct chat with Buyer_1'}, 'request': {'role': 'link', 'name': 'from Synthetic'}, 'button': {'role': 'button', 'name': 'View Request'}, 'trap': {'role': 'link', 'name': 'View Profile u/Other'}}}
                elif tail[:2] == ['get', 'attr']:
                    data = {'value': '/user/ChimeraElixir/' if tail[2] == '@profile' else '/chat/room/synthetic'}
                elif tail[:2] == ['get', 'html']:
                    data = {'html': '<rs-room-icon room="synthetic"></rs-room-icon><span class="last-message">synthetic <b>nested</b></span>'}
                else:
                    data = {}
                return native_response(command, data)
            result = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 'synthetic-session', 'expected_account': 'ChimeraElixir', 'database': str(db)}, runner=runner)
            # CONTRACT CHANGE: balanced requests + DMs scrolled to end is now ok (was unconditional incomplete_request_rows).
            self.assertEqual((result['status'], result.get('coverage')), ('ok', 'ui_scrolled_to_end'), result)
            self.assertEqual(result['request_count'], 1)
            self.assertTrue(result['inbox_verified'])
            self.assertEqual(result['account'], 'ChimeraElixir')
            self.assertFalse(any('-s' in call for call in calls))
            self.assertEqual([c[1] for c in calls if c[0] == 'navigate'], ['https://www.reddit.com/', 'https://www.reddit.com/chat/requests'])
            self.assertNotIn('synthetic nested', json.dumps(result))

    def test_complete_synthetic_request_observation(self):
        with tempfile.TemporaryDirectory() as d:
            db = self._database(Path(d))
            url = 'https://www.reddit.com/chat/'
            def runner(command, **kwargs):
                nonlocal url
                tail = command[5:]
                if tail[:2] == ['tab', 'list']:
                    data = {'tabs': [{'targetId': 'synthetic-tab', 'url': url, 'active': True}]}
                elif tail[:2] == ['get', 'url']:
                    data = {'url': url}
                elif tail[0] == 'navigate':
                    url = tail[1]; data = {}
                elif tail[0] == 'find':
                    data = {}  # navigation click on the Requests entry
                elif tail[:2] == ['eval', '-b']:
                    data = {'result': account_proof()}
                elif tail[0] == 'snapshot':
                    if '-s' in tail:
                        refs = {'profile': {'role': 'link', 'name': 'View Profile u/ChimeraElixir'}}
                    else:
                        refs = {'row': {'role': 'link', 'name': 'Direct chat with Buyer_1'}, 'request': {'role': 'link', 'name': 'from Main'}, 'view': {'role': 'button', 'name': 'View Request'}, 'additional': {'role': 'button', 'name': 'Additional requests'}}
                    data = {'snapshot': '', 'refs': refs}
                elif tail[:2] == ['get', 'attr']:
                    data = {'value': '/user/ChimeraElixir/' if tail[2] == '@profile' else '/chat/room/synthetic'}
                elif tail[:2] == ['get', 'html']:
                    data = {'html': '<rs-room-icon room="synthetic"></rs-room-icon><span class="last-message"> hi </span>'}
                else:
                    self.fail(f'unexpected command {tail}')
                return native_response(command, data)
            result = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 's', 'expected_account': 'ChimeraElixir', 'database': str(db)}, runner=runner)
            # Proves only: a collapsed "Additional requests" button blocks as incomplete_request_rows, with no DM scroll
            # (the runner fails on any command outside its list; `find` is only the navigation click). Spam-page parsing is unreachable here.
            self.assertEqual(result['status'], 'blocked', result)
            self.assertFalse(result['request_list_verified'])
            self.assertEqual(result['reason'], 'incomplete_request_rows')
            self.assertIsNone(result['request_count'])

    def _ui_collect(self, snaps, extra=('Buyer_2',), requests=NO_REQUESTS, pages=None, known=(), preview='hi'):
        with tempfile.TemporaryDirectory() as d:
            db = self._database(Path(d), extra)
            config = {'target_id': 'synthetic-tab', 'session': 's', 'expected_account': 'ChimeraElixir', 'database': str(db)}
            if pages is not None:  # url -> comment-eval result; keys are the campaign listings in order
                config['campaign'] = str(Path(d) / 'campaign.json')
                Path(config['campaign']).write_text(json.dumps({'posts': [{'url': u} for u in pages]}))
                with sqlite3.connect(db) as con:
                    for cid in known:
                        con.execute("INSERT INTO sources(buyer_id, source_kind, target_id, provenance, first_seen_at) VALUES (1, 'public_reply', ?, 'synthetic', '')", (cid,))
            runner, calls = ui_runner(snaps, requests, pages, preview)
            self.runner = runner
            result = inbox_collect.collect(config, runner=runner)
        return result, calls

    def test_preview_marks_who_spoke_last(self):
        # live Reddit previews start with "You: " when we sent the last message, else with the buyer's name
        stable = ['Buyer_1', 'Buyer_2']
        for preview, ours in (('\n   You: 8500 negotiable ', True), ('Buyer_1: price?', False)):
            with self.subTest(preview=preview):
                result, _ = self._ui_collect([stable, stable], preview=preview)
                self.assertEqual([c['last_from_us'] for c in result['conversations']], [ours, ours], result)

    def test_ui_hydration_race_waits_for_stable_dm_names(self):
        stable = ['Buyer_1', 'Buyer_2']
        result, calls = self._ui_collect([['Buyer_1'], stable, stable])
        self.assertEqual((result['status'], result.get('coverage')), ('ok', 'ui_scrolled_to_end'), result)
        self.assertEqual(result['monitored_usernames'], ['Buyer_1', 'Buyer_2'])
        self.assertEqual(len(result['conversations']), 2)
        # 2 hydration pauses (names changed once, then matched), then 2 end-of-list scroll pauses.
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [1, 1, 0.8, 0.8])

    def test_ui_hydration_never_stable_is_incomplete(self):
        result, calls = self._ui_collect([['Buyer_1', f'n{i}'] for i in range(20)])
        self.assertEqual((result['status'], result['reason']), ('blocked', 'incomplete_known_dm_coverage'), result)
        self.assertEqual(sum(c[0] == 'snapshot' for c in calls), 8)
        self.assertFalse(any(c[0] == 'scrollintoview' for c in calls))
        self.assertFalse(result['inbox_verified'])
        self.assertIsNone(result['request_count'])

    def test_ui_virtualized_known_buyer_found_after_scroll(self):
        result, calls = self._ui_collect([['Buyer_1'], ['Buyer_1'], ['Buyer_1', 'Buyer_2']])
        self.assertEqual((result['status'], result.get('coverage')), ('ok', 'ui_scrolled_to_end'), result)
        self.assertEqual([c['username'] for c in result['conversations']], ['Buyer_1', 'Buyer_2'])
        scrolls = [c for c in calls if c[0] == 'scrollintoview']
        self.assertEqual(scrolls[0], ['scrollintoview', '@dm2_0'])  # last DM ref of the stable snapshot

    def test_ui_end_not_reached_within_scroll_rounds_is_incomplete(self):
        result, calls = self._ui_collect([['Buyer_1'], ['Buyer_1']] + [['Buyer_1', f'n{i}'] for i in range(40)])
        self.assertEqual((result['status'], result['reason']), ('blocked', 'incomplete_known_dm_coverage'), result)
        # TEST TIGHTENING (M3): pin the exact round count so mutating SCROLL_ROUNDS fails.
        self.assertEqual(sum(c[0] == 'scrollintoview' for c in calls), inbox_collect.SCROLL_ROUNDS)
        self.assertFalse(result['inbox_verified'])
        self.assertNotIn('coverage', result)

    def test_ui_empty_dm_snapshot_after_scroll_is_not_end_of_list(self):
        # I1: all known buyers already read, then a post-scroll snapshot with zero DM links is not end evidence.
        result, calls = self._ui_collect([['Buyer_1', 'Buyer_2'], ['Buyer_1', 'Buyer_2'], []])
        self.assertEqual((result['status'], result.get('reason')), ('blocked', 'incomplete_known_dm_coverage'), result)
        self.assertNotIn('coverage', result)

    def test_ui_more_than_200_distinct_dms_is_incomplete(self):
        result, calls = self._ui_collect([['Buyer_1', 'Buyer_2'], ['Buyer_1', 'Buyer_2'], [f'n{i}' for i in range(201)]])
        self.assertEqual((result['status'], result['reason']), ('blocked', 'incomplete_known_dm_coverage'), result)

    def test_ui_known_buyer_missing_after_end_is_incomplete(self):
        result, calls = self._ui_collect([['Buyer_1']])
        self.assertEqual((result['status'], result['reason']), ('blocked', 'incomplete_known_dm_coverage'), result)
        self.assertEqual(sum(c[0] == 'scrollintoview' for c in calls), 2)  # reached end before concluding

    def test_ui_duplicate_known_buyer_in_one_snapshot_is_invalid_row(self):
        result, calls = self._ui_collect([['Buyer_1', 'buyer_1', 'Buyer_2']])
        self.assertEqual(result['reason'], 'invalid_buyer_row', result)

    def test_ui_additional_requests_unsupported_is_incomplete_request_rows(self):
        requests = {'rq': {'role': 'link', 'name': 'from A'}, 'vr': {'role': 'button', 'name': 'View Request'},
                    'more': {'role': 'button', 'name': 'Additional requests'}}
        result, calls = self._ui_collect([['Buyer_1', 'Buyer_2']], requests=requests)
        self.assertEqual((result['status'], result['reason']), ('blocked', 'incomplete_request_rows'), result)
        self.assertFalse(result['request_list_verified'])
        self.assertIsNone(result['request_count'])
        self.assertEqual(sum(c[0] == 'snapshot' for c in calls), 2)  # stopped before DM scrolling

    def test_ui_request_evidence_mismatch_is_blocked(self):
        link = lambda n: {'role': 'link', 'name': 'from ' + n}
        button = {'role': 'button', 'name': 'View Request'}
        cases = [('incomplete_request_rows', {'a': link('A'), 'b': link('B'), 'v': button}),
                 ('incomplete_request_rows', {'a': link('A'), 'v': button, **NO_REQUESTS}),
                 ('unverified_empty_requests', {})]
        for reason, requests in cases:
            with self.subTest(reason=reason, requests=requests):
                result, calls = self._ui_collect([['Buyer_1', 'Buyer_2']], requests=requests)
                self.assertEqual((result['status'], result['reason']), ('blocked', reason), result)
                self.assertFalse(result['request_list_verified'])
                self.assertIsNone(result['request_count'])
                self.assertFalse(any(c[0] == 'scrollintoview' for c in calls))

    def test_ui_empty_requests_counts_zero_and_passes_gate(self):
        result, calls = self._ui_collect([['Buyer_1', 'Buyer_2']])
        self.assertEqual((result['status'], result.get('coverage'), result['request_count'], result['request_list_verified']), ('ok', 'ui_scrolled_to_end', 0, True))
        self.assertEqual(result['request_signature'], inbox_collect.digest([]))
        count, found, extra = inbox_gate.observation(result)
        self.assertEqual((count, sorted(found)), (0, ['buyer_1', 'buyer_2']))

    def test_ui_request_identities_are_counted_and_signed(self):
        requests = {'b': {'role': 'link', 'name': 'from B'}, 'a': {'role': 'link', 'name': 'from A'},
                    'v1': {'role': 'button', 'name': 'View Request'}, 'v2': {'role': 'button', 'name': 'View Request'}}
        result, calls = self._ui_collect([['Buyer_1', 'Buyer_2']], requests=requests)
        self.assertEqual((result['status'], result['request_count']), ('ok', 2), result)
        self.assertEqual(result['request_signature'], inbox_collect.digest(['from A', 'from B']))
        self.assertEqual(inbox_gate.observation(result)[0], 2)

    def test_native_helpers_and_parser(self):
        url = 'https://www.reddit.com/chat/requests'
        def runner(command, **kwargs):
            tail = command[5:]
            if tail[:2] == ['tab', 'list']:
                data = {'tabs': [{'targetId': 't', 'url': url, 'active': True}]}
            elif tail[:2] == ['get', 'url']:
                data = {'url': url}
            elif tail[0] == 'snapshot':
                data = {'snapshot': '', 'refs': {'e1': {'role': 'link', 'name': 'from Synthetic'}}}
            elif tail[:2] == ['get', 'attr']:
                data = {'value': '/chat/room/synthetic'}
            else:
                data = {'html': '<rs-room-icon room="synthetic"></rs-room-icon><span class="last-message">synthetic <b>nested</b></span><span class="last-message-time">now</span><span class="badges"><b>1</b></span>'}
            return native_response(command, data)
        refs = inbox_collect._snapshot('s', 't', url, runner)
        self.assertEqual(inbox_collect._request_evidence(refs)['identities'], ['from Synthetic'])
        row = inbox_collect._dm_row('s', 't', url, 'e1', runner)
        self.assertEqual(row, {'href': '/chat/room/synthetic', 'room': 'synthetic', 'preview': 'synthetic nested', 'time': 'now', 'badges': '1'})

    def test_native_envelopes_reject_wrong_types(self):
        url = 'https://www.reddit.com/'
        for command_name in ('attr', 'html'):
            def runner(command, **kwargs):
                tail = command[5:]
                data = ({'tabs': [{'targetId': 't', 'url': url, 'active': True}]} if tail[:2] == ['tab', 'list'] else
                        {'url': url} if tail[:2] == ['get', 'url'] else {'value': 3, 'html': None})
                return native_response(command, data)
            with self.subTest(command_name=command_name), self.assertRaisesRegex(ValueError, 'invalid_agent_browser_json'):
                inbox_collect._get_native('s', 't', url, command_name, 'e1', runner)

    def test_invalid_original_buyer_rows_block_before_browser_without_leak(self):
        mutations = [
            ("UPDATE buyers SET canonical_username='other_2'", ()),
            ("UPDATE buyers SET canonical_username=NULL", ()),
            ("UPDATE buyers SET display_username=NULL", ()),
            ("UPDATE buyers SET display_username=?", (sqlite3.Binary(b'secret-content'),)),
            ("UPDATE buyers SET display_username='bad name'", ()),
            ("UPDATE buyers SET control_state=NULL", ()),
            ("INSERT INTO buyers SELECT * FROM buyers", ()),
        ]
        for sql, args in mutations:
            with self.subTest(sql=sql), tempfile.TemporaryDirectory() as d:
                db = self._database(Path(d))
                with sqlite3.connect(db) as con:
                    con.execute('CREATE TABLE replacement AS SELECT * FROM buyers')
                    con.execute('DROP TABLE buyers')
                    con.execute('ALTER TABLE replacement RENAME TO buyers')
                    con.execute(sql, args)
                before = db.read_bytes()
                with self.assertRaisesRegex(ValueError, '^invalid_buyer_state$'):
                    inbox_collect._database_users(db)
                with patch('inbox_collect.subprocess.run') as runner:
                    out = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 's', 'expected_account': 'ChimeraElixir', 'database': str(db)}, runner=runner)
                runner.assert_not_called()
                self.assertEqual(out['reason'], 'invalid_buyer_state')
                self.assertNotIn('secret-content', json.dumps(out))
                self.assertEqual(db.read_bytes(), before)

    def test_missing_required_column_blocks_collector_before_browser(self):
        with tempfile.TemporaryDirectory() as d:
            db = self._database(Path(d))
            with sqlite3.connect(db) as con:
                con.execute('DROP TABLE facts')
                con.execute('CREATE TABLE facts (x)')
            before = db.read_bytes()
            with patch('inbox_collect.subprocess.run') as runner:
                out = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 's', 'expected_account': 'ChimeraElixir', 'database': str(db)}, runner=runner)
            runner.assert_not_called()
            self.assertEqual(out['reason'], 'uninitialized_database')
            self.assertEqual(db.read_bytes(), before)

    def test_case_variant_and_extra_column_are_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            db = self._database(Path(d))
            with sqlite3.connect(db) as con:
                con.execute('ALTER TABLE facts ADD COLUMN extra TEXT')
                con.execute("UPDATE buyers SET display_username='bUYer_1'")
            self.assertEqual(inbox_collect._database_users(db), ({'buyer_1': ('bUYer_1', 'bot_active')}, {'buyer_1'}))

    def test_initialized_empty_database_has_no_expected_users(self):
        with tempfile.TemporaryDirectory() as d:
            db = self._database(Path(d))
            with sqlite3.connect(db) as con:
                con.execute('delete from sources')
                con.execute('delete from buyers')
            self.assertEqual(inbox_collect._database_users(db), ({}, set()))

    def test_missing_database_is_not_created(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / 'missing.sqlite3'
            out = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 'synthetic-session', 'expected_account': 'ChimeraElixir', 'database': str(db)})
            self.assertEqual(out['status'], 'blocked')
            self.assertIsNone(out['request_count'])
            self.assertFalse(db.exists())

    def test_uninitialized_database_is_rejected_without_content_leak(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / 'synthetic.sqlite3'
            with sqlite3.connect(db) as con:
                con.execute('create table buyers (id integer)')
            out = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 'synthetic-session', 'expected_account': 'ChimeraElixir', 'database': str(db)})
            self.assertEqual(out['reason'], 'uninitialized_database')
            self.assertFalse(out['inbox_verified'])
            self.assertNotIn('preview', json.dumps(out))

    def watch(self, pages, known=()):
        return self._ui_collect([['Buyer_1', 'Buyer_2']], pages=pages, known=known)

    def test_new_comment_detected_with_post_context_and_known_own_automod_ignored(self):
        pages = {POST_A: page(comment('new1', 'Buyer_9'), comment('old1'), comment('mine', 'ChimeraElixir'),
                              comment('bot', 'AutoModerator'), comment('rep', 'Buyer_8', 't1_new1', '1')),
                 POST_B: page()}
        result, calls = self.watch(pages, known=['t1_old1'])
        self.assertEqual(result['status'], 'ok', result)
        self.assertEqual(result['new_comments'], [
            {'post_url': POST_A, 'comment_id': 't1_new1', 'author': 'Buyer_9', 'parent_id': 't3_abc123'},
            {'post_url': POST_A, 'comment_id': 't1_rep', 'author': 'Buyer_8', 'parent_id': 't1_new1'}])
        self.assertEqual(result['comments_signature'], inbox_collect.digest([[POST_A, 't1_new1'], [POST_A, 't1_rep']]))
        self.assertEqual([c[1] for c in calls if c[0] == 'navigate'],
                         ['https://www.reddit.com/', 'https://www.reddit.com/chat/requests', POST_A, POST_B, 'https://www.reddit.com/chat/requests'])
        self.assertEqual(calls[-1][0], 'get')  # ended on the guarded return navigation
        self.assertNotIn('body', json.dumps(result))
        self.assertEqual(inbox_gate.observation(result)[2]['comments_signature'], result['comments_signature'])

    def test_call_budget_per_listing(self):
        _, base = self._ui_collect([['Buyer_1', 'Buyer_2']])  # no campaign: comment watch off
        result, calls = self.watch({POST_A: page(), POST_B: page()})
        self.assertEqual(len(calls) - len(base), 2 * 8 + 5)  # 8 native calls per listing + 5 to return to requests

    def test_all_known_is_empty_and_signature_stable(self):
        pages = {POST_A: page(comment('old1'), comment('old2'))}
        first, _ = self.watch(pages, known=['t1_old1', 't1_old2'])
        second, _ = self.watch(pages, known=['t1_old1', 't1_old2'])
        self.assertEqual((first['new_comments'], first['comments_signature']), ([], inbox_collect.digest([])))
        self.assertEqual(first['comments_signature'], second['comments_signature'])
        third, _ = self.watch(pages, known=['t1_old1'])
        self.assertNotEqual(third['comments_signature'], first['comments_signature'])

    def test_megathread_rows_pass_through_and_script_is_scoped_to_our_comment(self):
        pages = {MEGA: page(comment('r1', parent='t1_ownc1d', depth='1'), comment('r2', 'ChimeraElixir', 't1_r1', '2')),
                 POST_A: page()}
        result, calls = self.watch(pages)
        self.assertEqual([c['comment_id'] for c in result['new_comments']], ['t1_r1'])
        scripts = [base64.b64decode(c[2]).decode() for c in calls if c[:2] == ['eval', '-b']][-2:]
        self.assertIn('"t1_ownc1d"', scripts[0])
        self.assertIn('const OWN=null', scripts[1])

    def test_comment_page_navigations_get_the_long_timeout(self):
        self.watch({MEGA: page(), POST_A: page()})
        t = dict(self.runner.timeouts)
        self.assertEqual([t[MEGA], t[POST_A]], [40, 40])
        self.assertEqual(t['https://www.reddit.com/'], 40)  # live: home feed can outlast 15 s; all navigations outwait agent-browser's 25 s load wait

    def test_more_or_bad_shape_is_incomplete_comment_rows(self):
        bad = [page(comment('a'), more=True), page(post=False), None, {'comments': []}, page({'id': 'x', 'author': 'a', 'parent': 't3_a', 'depth': '0'}),
               {**page(), 'more': 'no'}, {**page(), 'comments': {}}, page({**comment('a'), 'depth': None})]
        for value in bad:
            with self.subTest(value=value):
                result, _ = self.watch({POST_A: value})
                self.assertEqual((result['status'], result['reason']), ('blocked', 'incomplete_comment_rows'), result)
                self.assertNotIn('comments_signature', result)

    def test_unjournalable_authors_are_not_new_comments(self):
        # review N1: '[deleted]' etc. can never get a journal disposition, so the checked ACK would wake forever
        result, _ = self.watch({POST_A: page(comment('ok1'), comment('del1', author='[deleted]'), comment('x1', author='ab'))})
        self.assertEqual([c['comment_id'] for c in result['new_comments']], ['t1_ok1'])

    def test_failure_on_later_listing_blocks_and_returns_to_requests(self):
        result, calls = self.watch({POST_A: page(comment('new1')), POST_B: page(more=True)})
        self.assertEqual(result['reason'], 'incomplete_comment_rows')
        self.assertEqual([c[1] for c in calls if c[0] == 'navigate'][-1], 'https://www.reddit.com/chat/requests')

    def test_navigation_failure_is_incomplete_comment_rows(self):
        real = inbox_collect._navigate
        def nav(session, target, current, nxt, runner, timeout=40):
            if '/comments/' in nxt:
                raise ValueError('unexpected_location')
            return real(session, target, current, nxt, runner, timeout=timeout)
        err = io.StringIO()
        with patch.object(inbox_collect, '_navigate', nav), contextlib.redirect_stderr(err):
            result, _ = self.watch({POST_A: page()})
        self.assertEqual((result['status'], result['reason']), ('blocked', 'incomplete_comment_rows'))
        self.assertIn('ValueError: unexpected_location', err.getvalue())  # the simulated failure, not a TypeError from the fake

    def test_comment_phase_deadline_stops_before_the_next_listing_and_returns_to_requests(self):
        ticks = iter([0, 10, 541])  # collect() start, before listing A, before listing B
        clock = SimpleNamespace(monotonic=lambda: next(ticks, 541))
        err = io.StringIO()
        with patch.object(inbox_collect, 'time', clock), contextlib.redirect_stderr(err):
            result, calls = self.watch({POST_A: page(comment('new1')), POST_B: page()})
        self.assertEqual((result['status'], result.get('reason')), ('blocked', 'incomplete_comment_rows'))
        self.assertNotIn('new_comments', result)
        urls = [c[1] for c in calls if c[0] == 'navigate']
        self.assertNotIn(POST_B, urls)
        self.assertEqual(urls[-2:], [POST_A, 'https://www.reddit.com/chat/requests'])

    def test_invalid_campaign_blocks_before_browser(self):
        good = {'posts': [{'url': POST_A}]}
        cases = [('relative.json', good), ('campaign.json', None), ('campaign.json', {'posts': []}), ('campaign.json', {}),
                 ('campaign.json', {'posts': [{'url': 'https://evil.example/r/x/comments/a1/s/'}]}),
                 ('campaign.json', {'posts': [{'url': POST_A + '?x=1'}]}),
                 ('campaign.json', {'posts': [{'url': 'http://www.reddit.com/r/x/comments/a1/s/'}]}),
                 ('campaign.json', {'posts': [{'url': 'https://www.reddit.com/r/x/comments/a1/comment/xyz/extra/'}]}),
                 ('campaign.json', {'posts': [{}]})]
        for name, body in cases:
            with self.subTest(name=name, body=body), tempfile.TemporaryDirectory() as d:
                db = self._database(Path(d))
                path = name if name.startswith('relative') else str(Path(d) / name)
                if body is not None:
                    Path(d, name).write_text(json.dumps(body))
                with patch('inbox_collect.subprocess.run') as runner:
                    out = inbox_collect.collect({'target_id': 'synthetic-tab', 'session': 's', 'expected_account': 'ChimeraElixir', 'database': str(db), 'campaign': path}, runner=runner)
                runner.assert_not_called()
                self.assertEqual((out['status'], out['reason']), ('blocked', 'invalid_config'))


HARNESS = r"""
const {tree,script}=JSON.parse(require('fs').readFileSync(0,'utf8'));
let clicks=0;
const match=(e,sel)=>sel.split(',').some(p=>{
  const m=/^\s*([a-z-]+)(?:\[([a-z-]+)(?:(\*?=)"([^"]*)")?\])?\s*$/.exec(p); if(!m) throw Error('selector '+p);
  if(e.localName!==m[1]) return false; if(!m[2]) return true;
  const v=e.attrs[m[2]]; return v!==undefined&&(!m[3]||(m[3]==='='?v===m[4]:v.includes(m[4])));});
const build=(s,parent)=>{
  const e={localName:s.tag,attrs:s.attrs||{},parent,
    getAttribute(k){return k in this.attrs?this.attrs[k]:null},
    get offsetParent(){return this.spec.hidden?null:(this.parent||{})},
    querySelectorAll(sel){const out=[];const walk=n=>n.kids.forEach(k=>{if(match(k,sel))out.push(k);walk(k)});walk(this);return out},
    querySelector(sel){return this.querySelectorAll(sel)[0]||null},
    click(){const t=this.localName==='button'?this.parent:this; clicks++;
      if(t.spec.loads){const p=t.parent;p.kids.splice(p.kids.indexOf(t),1,...t.spec.loads.map(l=>build(l,p)))}}};
  e.spec=s; e.kids=(s.kids||[]).map(k=>build(k,e)); return e;};
global.document=build({tag:'#document',kids:tree},null);
global.setTimeout=f=>queueMicrotask(f);
(async()=>console.log(JSON.stringify({result:await eval(script),clicks})))();
"""


def el(tag, attrs=None, *kids, **extra):
    return {'tag': tag, 'attrs': attrs or {}, 'kids': list(kids), **extra}


def sc(cid, depth='0', parent=None, *kids, author='Buyer_9'):
    attrs = {'thingid': 't1_' + cid, 'author': author, 'depth': depth, 'postid': 't3_abc123', 'permalink': '/x'}
    if parent:
        attrs['parentid'] = 't1_' + parent
    return el('shreddit-comment', attrs, *kids)


MORE = '/svc/shreddit/more-comments/abc?commentId=t1_x'


def partial(**extra):
    return el('faceplate-partial', {'slot': 'children', 'loading': 'action', 'src': MORE}, el('button'), **extra)


@unittest.skipUnless(shutil.which('node'), 'node required')
class CommentScriptTest(unittest.TestCase):
    """Run the real eval script under node against a minimal getAttribute-only DOM."""
    def run_js(self, own, *tree):
        out = subprocess.run(['node', '-e', HARNESS], input=json.dumps({'tree': list(tree), 'script': inbox_collect._comments_script(own)}),
                             capture_output=True, text=True, timeout=30, check=True)
        got = json.loads(out.stdout)
        return got['result'], got['clicks']

    def ids(self, result):
        return [c['id'] for c in result['comments']]

    def test_post_scope_is_the_comment_tree_with_attribute_reads_and_postid_for_top_level(self):
        result, clicks = self.run_js(None, el('shreddit-post'), sc('outside'),
                                     el('shreddit-comment-tree', {}, sc('a', '0', None, sc('b', '1', 'a')),
                                        el('faceplate-partial', {'loading': 'lazy', 'src': '/svc/user-drawer'})))
        self.assertEqual(result, {'post': True, 'more': False, 'comments': [
            {'id': 't1_a', 'author': 'Buyer_9', 'parent': 't3_abc123', 'depth': '0'},
            {'id': 't1_b', 'author': 'Buyer_9', 'parent': 't1_a', 'depth': '1'}]})
        self.assertEqual(clicks, 0)

    def test_megathread_scope_is_descendants_of_our_comment_and_foreign_markers_are_ignored(self):
        tree = el('shreddit-comment-tree', {}, sc('other', '0', None, sc('o1', '1', 'other'), partial()),
                  sc('own', '0', None, sc('r1', '1', 'own', sc('r2', '2', 'r1'))), sc('late'),
                  el('a', {'slot': 'more-comments-permalink'}))
        result, clicks = self.run_js('own', el('shreddit-post'), tree)
        self.assertEqual((self.ids(result), result['more'], result['post'], clicks), (['t1_r1', 't1_r2'], False, True, 0))
        self.assertEqual(result['comments'][0]['parent'], 't1_own')

    def test_missing_own_comment_is_not_a_scope(self):
        result, _ = self.run_js('own', el('shreddit-post'), el('shreddit-comment-tree', {}, sc('other')))
        self.assertEqual((result['post'], result['comments']), (False, []))

    def test_post_page_without_comment_tree_is_not_complete(self):
        # fail closed: an unhydrated/absent tree must never read as "post rendered, zero comments"
        result, _ = self.run_js(None, el('shreddit-post'))
        self.assertEqual((result['post'], result['comments']), (False, []))
        with self.assertRaisesRegex(ValueError, 'incomplete_comment_rows'):
            inbox_collect._comment_rows(result)

    def test_scoped_marker_is_expanded_by_clicking_its_button(self):
        loaded = [sc('r2', '1', 'own')]
        result, clicks = self.run_js('own', el('shreddit-comment-tree', {}, sc('own', '0', None, sc('r1', '1', 'own'), partial(loads=loaded))))
        self.assertEqual((self.ids(result), result['more'], clicks), (['t1_r1', 't1_r2'], False, 1))

    def test_nested_expansion_takes_a_second_round_and_post_scope_expands_too(self):
        deeper = partial(loads=[sc('r3', '2', 'r2')])
        result, clicks = self.run_js(None, el('shreddit-post'), el('shreddit-comment-tree', {}, sc('a'), partial(loads=[sc('r2', '1', 'a', deeper)])))
        self.assertEqual((self.ids(result), result['more'], clicks), (['t1_a', 't1_r2', 't1_r3'], False, 2))

    def test_marker_that_never_loads_stays_incomplete_after_three_rounds(self):
        result, clicks = self.run_js('own', el('shreddit-comment-tree', {}, sc('own', '0', None, partial())))
        self.assertEqual((result['more'], clicks), (True, 3))

    def test_permalink_marker_in_scope_is_incomplete_and_never_followed(self):
        result, clicks = self.run_js('own', el('shreddit-comment-tree', {}, sc('own', '0', None, sc('r1', '1', 'own'),
                                                                                  el('a', {'slot': 'more-comments-permalink'}))))
        self.assertEqual((result['more'], clicks), (True, 0))

    def test_hidden_permalink_placeholder_is_not_a_marker(self):
        # live: a real listing renders a hidden "More replies" anchor although every reply is loaded
        result, clicks = self.run_js(None, el('shreddit-post'), el('shreddit-comment-tree', {}, sc('a', '0', None, sc('b', '1', 'a'),
                                                                                                   el('a', {'slot': 'more-comments-permalink'}, hidden=True))))
        self.assertEqual((self.ids(result), result['more'], clicks), (['t1_a', 't1_b'], False, 0))
