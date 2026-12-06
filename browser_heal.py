"""Pre-collector self-heal: re-attach agent-browser to desktop Chrome and recreate our dedicated tab.

Never auto-launches headless Chrome: before `connect`, the only session command run is
`get cdp-url`, which the CLI documents as "Never launches a browser".
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

from inbox_collect import _allowed_url, agent_browser

PORT_FILE = Path.home() / '.config/google-chrome/DevToolsActivePort'
REQUESTS_URL = 'https://www.reddit.com/chat/requests'  # the collector's own start page
WS_PATH = re.compile(r'/devtools/browser/([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})')


def _endpoint(port_file):
    """Return (ws_url, uuid) from the exact two-line DevToolsActivePort file."""
    try:
        with open(port_file, encoding='ascii') as f:
            lines = f.read(257).splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError('devtools_port_invalid') from exc
    match = WS_PATH.fullmatch(lines[1]) if len(lines) == 2 else None
    if lines[:1] != ['9222'] or not match:
        raise ValueError('devtools_port_invalid')
    return 'ws://127.0.0.1:9222' + lines[1], match.group(1)


def _rewrite_target(path, config, target):
    config = {**config, 'target_id': target}
    fd, tmp = tempfile.mkstemp(prefix='.browser-heal-', dir=path.parent)  # mkstemp is 0600
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(config, f, indent=2, sort_keys=True)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def heal(collector_config_path, runner=subprocess.run, port_file=PORT_FILE, sleep=time.sleep):
    out = {'status': 'ok', 'reconnected': False, 'target_changed': False}
    try:
        path = Path(collector_config_path)
        config = json.loads(path.read_text(encoding='utf-8'))
        session, target = config['session'], config['target_id']
        if not isinstance(target, str) or not target:
            raise ValueError('invalid_config')
        ws, uuid = _endpoint(port_file)

        def run(*args, timeout=10):
            # idle timeout 0 also covers a daemon that this very command spawns
            env = {**os.environ, 'AGENT_BROWSER_IDLE_TIMEOUT_MS': '0'}
            return agent_browser(session, *args, timeout=timeout,
                                 runner=lambda cmd, **kw: runner(cmd, env=env, **kw))['data']

        def tabs():
            return run('tab', 'list')['tabs']

        try:
            attached = uuid in json.dumps(run('get', 'cdp-url'))  # documented never-launch check
        except ValueError:
            attached = False
        if not attached:
            try:
                run('connect', ws, timeout=25)
            except ValueError as exc:
                raise ValueError('connect_failed') from exc
            out['reconnected'] = True
        current = tabs()
        def verify(target_id):
            active = [t for t in tabs() if t['active']]
            if (len(active) != 1 or active[0]['targetId'] != target_id or not _on_requests(active[0]['url'])
                    or not _on_requests(run('get', 'url')['url'])):
                raise ValueError('tab_verify_failed')

        known = [t for t in current if t['targetId'] == target]
        def foreground(tab):
            # live: agent-browser can mark its tab "active" while another tab is in front in Chrome; a hidden tab gets
            # ~1 s timers and no paint (menus never open), so always re-select it (raises it) and prove it is rendered.
            run('tab', _tab_id(tab))
            if run('eval', 'document.visibilityState').get('result') != 'visible':
                raise ValueError('tab_hidden')  # e.g. Chrome window minimised: only the owner can fix that

        if known:
            foreground(known[0])
            if not _allowed_url(known[0]['url']):  # left on a room/login/query URL: the collector would block every tick
                try:
                    run('navigate', REQUESTS_URL, timeout=30)
                except ValueError:  # a heavy page can miss the CLI's load wait after the URL changed; verify decides
                    pass
                verify(target)
            return out
        # Chrome restarted: open one dedicated tab; foreign tabs are never closed or navigated.
        before = {t['targetId'] for t in current}
        run('tab', 'new', REQUESTS_URL)
        for _ in range(5):
            new = [t for t in tabs() if t['targetId'] not in before]
            if len(new) == 1 and _on_requests(new[0]['url']):
                break
            sleep(1)
        else:
            raise ValueError('tab_verify_failed')
        foreground(new[0])
        verify(new[0]['targetId'])
        _rewrite_target(path, config, new[0]['targetId'])
        out['target_changed'] = True
    except (OSError, ValueError, KeyError, TypeError) as exc:
        reason = str(exc)
        out.update(status='blocked', reason=reason if re.fullmatch(r'[a-z_]+', reason) else type(exc).__name__)
    return out


def _tab_id(tab):
    # `tab <ref>` takes the `tabId` from `tab list` (e.g. 't2'), not the CDP targetId.
    if not isinstance(tab.get('tabId'), str) or not tab['tabId']:
        raise ValueError('invalid_tab_id')
    return tab['tabId']


def _on_requests(url):
    return _allowed_url(url) and urlsplit(url).path == '/chat/requests'


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True, type=Path)
    print(json.dumps(heal(parser.parse_args(argv).config), sort_keys=True, separators=(',', ':')))
    return 0  # status is in the JSON, like the collector


if __name__ == '__main__':
    raise SystemExit(main())
