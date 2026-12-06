"""Synthetic tests for browser_heal; a fake agent-browser runner, no real subprocess or browser."""
import contextlib
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import browser_heal

UUID = 'fad48a04-065e-4b97-adff-14cda923ed4c'
WS = 'ws://127.0.0.1:9222/devtools/browser/' + UUID
REQUESTS = 'https://www.reddit.com/chat/requests'


class FakeAgentBrowser:
    """Tiny agent-browser model: any command other than get cdp-url/connect on a detached session auto-launches."""
    def __init__(self, cdp=None, tabs=None, fail=(), new_url=REQUESTS, stuck=False, visibility='visible'):
        self.cdp, self.fail, self.new_url, self.stuck, self.visibility = cdp, set(fail), new_url, stuck, visibility
        self.tabs = tabs if tabs is not None else []
        self.calls, self.envs, self.launched = [], [], False

    def __call__(self, cmd, **kwargs):
        assert cmd[:2] == ['agent-browser', '--session'] and cmd[3:5] == ['--pin-tab', '--json'], cmd
        args = tuple(cmd[5:])
        self.calls.append(args)
        self.envs.append((kwargs.get('env') or {}).get('AGENT_BROWSER_IDLE_TIMEOUT_MS'))
        if args[0] in self.fail:
            return subprocess.CompletedProcess(cmd, 1, '', 'boom')
        if args[:2] == ('get', 'cdp-url'):
            if self.cdp is None:
                return self.reply(cmd, success=False, error='no browser')
            return self.reply(cmd, data={'cdpUrl': self.cdp})
        if args[0] == 'connect':
            self.cdp = args[1]
            return self.reply(cmd, data={'connected': True})
        if self.cdp is None:
            self.launched = True  # a bare command would have launched headless Chrome
        if args[:2] == ('tab', 'list'):
            return self.reply(cmd, data={'tabs': [dict(t) for t in self.tabs], 'lifecycle': {}})
        if args[:2] == ('tab', 'new'):
            self.activate(None)
            self.tabs.append({'targetId': 'NEWTAB', 'tabId': 't9', 'url': self.new_url, 'active': True})
            return self.reply(cmd, data={'targetId': 'NEWTAB'})
        if args[0] == 'tab':
            if args[1] not in {t.get('tabId') for t in self.tabs}:  # the CLI rejects CDP target ids here
                return subprocess.CompletedProcess(cmd, 1, '', 'unknown tab')
            self.activate(next(t['targetId'] for t in self.tabs if t.get('tabId') == args[1]))
            return self.reply(cmd, data={})
        if args[0] == 'navigate':  # acts on the active tab; `stuck` models a navigation that never lands
            active = next(t for t in self.tabs if t['active'])
            active['url'] = active['url'] if self.stuck else args[1]
            return self.reply(cmd, data={'targetId': active['targetId'], 'title': 't', 'url': active['url'], 'lifecycle': {}})
        if args[:2] == ('get', 'url'):
            active = next(t for t in self.tabs if t['active'])
            return self.reply(cmd, data={'url': active['url'], 'lifecycle': {}})
        if args == ('eval', 'document.visibilityState'):
            return self.reply(cmd, data={'result': self.visibility, 'origin': 'x'})
        raise AssertionError(args)

    def activate(self, target):
        for tab in self.tabs:
            tab['active'] = tab['targetId'] == target

    @staticmethod
    def reply(cmd, data=None, success=True, error=None):
        body = {'success': success, 'data': data, 'error': error}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(body), '')


class BrowserHealTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / 'collector.json'
        self.body = {'session': 'tixseller-cheap', 'target_id': 'OLD', 'expected_account': 'ChimeraElixir', 'output': '/x'}
        self.config.write_text(json.dumps(self.body))
        self.config.chmod(0o600)
        self.port = self.root / 'DevToolsActivePort'
        self.port.write_text('9222\n/devtools/browser/' + UUID)

    def heal(self, fake):
        return browser_heal.heal(self.config, runner=fake, port_file=self.port, sleep=lambda s: None)

    def tab(self, target, active=True, url='https://www.reddit.com/'):
        return {'targetId': target, 'tabId': {'OLD': 't1', 'OTHER': 't2', 'USER': 't3'}[target], 'url': url, 'active': active}

    def test_healthy_attached_is_noop(self):
        fake = FakeAgentBrowser(cdp=WS, tabs=[self.tab('OLD')])
        before = self.config.read_bytes()
        self.assertEqual(self.heal(fake), {'status': 'ok', 'reconnected': False, 'target_changed': False})
        # live: agent-browser can call its tab "active" while another tab is in front in Chrome, so always
        # re-select (which raises it) and prove it is rendered; hidden tabs get throttled timers and no paint.
        self.assertEqual(fake.calls, [('get', 'cdp-url'), ('tab', 'list'), ('tab', 't1'), ('eval', 'document.visibilityState')])
        self.assertEqual(self.config.read_bytes(), before)

    def test_hidden_bot_tab_blocks(self):
        fake = FakeAgentBrowser(cdp=WS, tabs=[self.tab('OLD')], visibility='hidden')
        self.assertEqual(self.heal(fake)['reason'], 'tab_hidden')

    def test_dead_daemon_connects_before_any_launching_command(self):
        fake = FakeAgentBrowser(cdp=None, tabs=[self.tab('OLD')])
        out = self.heal(fake)
        self.assertEqual(out, {'status': 'ok', 'reconnected': True, 'target_changed': False})
        self.assertEqual(fake.calls[:2], [('get', 'cdp-url'), ('connect', WS)])
        self.assertFalse(fake.launched)
        self.assertEqual(set(fake.envs), {'0'})

    def test_attached_to_other_browser_reconnects(self):
        fake = FakeAgentBrowser(cdp='ws://127.0.0.1:41111/devtools/browser/' + '0' * 8 + UUID[8:], tabs=[self.tab('OLD')])
        self.assertTrue(self.heal(fake)['reconnected'])
        self.assertIn(('connect', WS), fake.calls)

    def test_existing_target_not_active_is_selected(self):
        fake = FakeAgentBrowser(cdp=WS, tabs=[self.tab('OTHER'), self.tab('OLD', active=False)])
        out = self.heal(fake)
        self.assertEqual((out['status'], out['target_changed']), ('ok', False))
        self.assertIn(('tab', 't1'), fake.calls)
        self.assertEqual([a for a in fake.calls if a[0] == 'tab' and a[1:] not in (('list',), ('new', REQUESTS))], [('tab', 't1')])
        self.assertEqual(json.loads(self.config.read_text())['target_id'], 'OLD')

    def test_missing_target_opens_dedicated_tab_and_rewrites_config(self):
        foreign = self.tab('USER', url='https://example.com/')
        fake = FakeAgentBrowser(cdp=None, tabs=[foreign])
        out = self.heal(fake)
        self.assertEqual(out, {'status': 'ok', 'reconnected': True, 'target_changed': True})
        self.assertIn(('tab', 'new', REQUESTS), fake.calls)
        self.assertIn(('tab', 't9'), fake.calls)
        self.assertEqual({a[0] for a in fake.calls} & {'navigate', 'open', 'close'}, set())
        self.assertNotIn('close', [a[1] for a in fake.calls if a[0] == 'tab' and len(a) > 1])
        saved = json.loads(self.config.read_text())
        self.assertEqual(saved, {**self.body, 'target_id': 'NEWTAB'})
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith('.')], [])

    def test_known_tab_on_a_disallowed_url_is_navigated_back_to_requests(self):
        for url in ('https://www.reddit.com/chat/room/synthetic-room', 'https://www.reddit.com/?utm=1', 'https://example.com/login'):
            for active in (True, False):
                with self.subTest(url=url, active=active):
                    other = self.tab('OTHER', active=not active, url='https://example.com/other')
                    fake = FakeAgentBrowser(cdp=WS, tabs=[other, self.tab('OLD', active=active, url=url)])
                    before = self.config.read_bytes()
                    out = self.heal(fake)
                    self.assertEqual(out, {'status': 'ok', 'reconnected': False, 'target_changed': False})
                    self.assertEqual([a for a in fake.calls if a[0] == 'navigate'], [('navigate', REQUESTS)])
                    self.assertEqual(fake.calls.count(('tab', 't1')), 1)  # always raise our tab before navigating it
                    self.assertEqual({t['targetId']: t['url'] for t in fake.tabs}, {'OTHER': 'https://example.com/other', 'OLD': REQUESTS})
                    self.assertTrue(next(t for t in fake.tabs if t['targetId'] == 'OLD')['active'])
                    self.assertEqual(self.config.read_bytes(), before)

    def test_known_tab_on_an_allowed_url_is_not_navigated(self):
        for url in ('https://www.reddit.com/', 'https://www.reddit.com/chat/requests', 'https://www.reddit.com/r/synthetic/comments/abc123/slug/'):
            with self.subTest(url=url):
                fake = FakeAgentBrowser(cdp=WS, tabs=[self.tab('OLD', url=url)])
                self.assertEqual(self.heal(fake)['status'], 'ok')
                self.assertNotIn('navigate', {a[0] for a in fake.calls})

    def test_navigation_that_does_not_land_blocks(self):
        for kind in ('stuck', 'fails'):
            with self.subTest(kind):
                fake = FakeAgentBrowser(cdp=WS, tabs=[self.tab('OLD', url='https://example.com/login')], stuck=kind == 'stuck', fail={'navigate'} if kind == 'fails' else ())
                out = self.heal(fake)
                self.assertEqual((out['status'], out['reason'], out['target_changed']), ('blocked', 'tab_verify_failed', False))

    def test_no_real_listing_url_is_hardcoded(self):
        source = Path(browser_heal.__file__).read_text()
        self.assertFalse(hasattr(browser_heal, 'CAMPAIGN_URL') or hasattr(browser_heal, 'POST_PATH'))
        self.assertNotIn('/r/', source)

    def test_tab_without_usable_tab_id_blocks(self):
        for tab_id in (None, '', 5):
            with self.subTest(tab_id=tab_id):
                old = self.tab('OLD', active=False)
                old['tabId'] = tab_id
                fake = FakeAgentBrowser(cdp=WS, tabs=[old])
                out = self.heal(fake)
                self.assertEqual((out['status'], out['reason']), ('blocked', 'invalid_tab_id'))
                self.assertEqual([a for a in fake.calls if a[0] == 'tab' and a[1] != 'list'], [])

    def test_new_tab_that_never_reaches_post_blocks_without_rewrite(self):
        fake = FakeAgentBrowser(cdp=WS, tabs=[], new_url='about:blank')
        before = self.config.read_bytes()
        out = self.heal(fake)
        self.assertEqual((out['status'], out['reason'], out['target_changed']), ('blocked', 'tab_verify_failed', False))
        self.assertEqual(self.config.read_bytes(), before)

    def test_invalid_devtools_port_blocks_without_running_anything(self):
        bad = {'wrong_port': '9223\n/devtools/browser/' + UUID, 'bad_uuid': '9222\n/devtools/browser/not-a-uuid',
               'extra_line': '9222\n/devtools/browser/' + UUID + '\nextra', 'one_line': '9222',
               'empty': '', 'oversize': '9222\n' + 'a' * 5000, 'path_trick': '9222\n/devtools/browser/' + UUID + '/../x'}
        for name, text in bad.items():
            with self.subTest(name):
                self.port.write_text(text)
                fake = FakeAgentBrowser(cdp=WS, tabs=[self.tab('OLD')])
                out = self.heal(fake)
                self.assertEqual((out['status'], out['reason'], out['reconnected']), ('blocked', 'devtools_port_invalid', False))
                self.assertEqual(fake.calls, [])
        self.port.unlink()
        self.assertEqual(self.heal(FakeAgentBrowser())['reason'], 'devtools_port_invalid')

    def test_connect_failure_blocks_and_never_launches(self):
        fake = FakeAgentBrowser(cdp=None, tabs=[self.tab('OLD')], fail={'connect'})
        before = self.config.read_bytes()
        out = self.heal(fake)
        self.assertEqual((out['status'], out['reason'], out['reconnected']), ('blocked', 'connect_failed', False))
        self.assertEqual(fake.calls, [('get', 'cdp-url'), ('connect', WS)])
        self.assertFalse(fake.launched)
        self.assertEqual(self.config.read_bytes(), before)

    def test_invalid_collector_config_blocks(self):
        for text in ('not json', '[]', json.dumps({'session': 'bad session!', 'target_id': 'OLD'}), json.dumps({'session': 's'})):
            with self.subTest(text=text):
                self.config.write_text(text)
                fake = FakeAgentBrowser()
                self.assertEqual(self.heal(fake)['status'], 'blocked')
                self.assertEqual(fake.calls, [])

    def test_main_prints_json_and_exits_zero_even_when_blocked(self):
        buf = io.StringIO()
        with patch('browser_heal.heal', return_value={'status': 'blocked', 'reconnected': False, 'target_changed': False, 'reason': 'x'}), \
                contextlib.redirect_stdout(buf):
            self.assertEqual(browser_heal.main(['--config', str(self.config)]), 0)
        self.assertEqual(json.loads(buf.getvalue())['status'], 'blocked')


if __name__ == '__main__':
    unittest.main()
