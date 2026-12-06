"""Read-only Reddit inbox metadata collector driven by agent-browser CLI."""
import argparse
import base64
import hashlib
from contextlib import closing
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import subprocess
import tempfile
import time
from urllib.parse import unquote, urlsplit

from buyer_context import CONTROL_STATES, SCHEMA_SQL, USERNAME_RE

SAFE_REASONS = {'invalid_config', 'uninitialized_database', 'invalid_buyer_state', 'unexpected_location', 'account_mismatch', 'tab_mismatch', 'invalid_buyer_row', 'incomplete_known_dm_coverage', 'incomplete_request_rows', 'incomplete_comment_rows', 'unverified_empty_requests', 'agent_browser_timeout', 'invalid_agent_browser_json', 'agent_browser_failed', 'invalid_agent_browser_command'}
ALLOWED_PATHS = ('/', '/chat/', '/chat/requests', '/chat/requests/spam')
HYDRATE_READS = 8
COMMENT_DEADLINE = 540  # seconds since collect() start; the watcher kills the collector at 600
SCROLL_ROUNDS = 20
_sleep = time.sleep  # test seam
SKIP_AUTHORS = {'chimeraelixir', 'automoderator'}
# Result key -> shreddit-comment attribute. Live attribute names live only here.
COMMENT_ATTRS = {'id': 'thingid', 'author': 'author', 'parent': 'parentid', 'depth': 'depth'}
POST_ATTR = 'postid'  # parent of a top-level comment (it has no parentid)
# Post pages (slug) or megathread permalinks (/comment/<cid>/); group 1 is our comment id on the latter.
LISTING_RE = re.compile(r'https://www\.reddit\.com/r/[A-Za-z0-9_]+/comments/[a-z0-9]+/(?:comment/([a-z0-9]+)/|(?:[A-Za-z0-9_]+/)?)')


def agent_browser(session, *args, runner=subprocess.run, timeout=15):
    """Run one bounded native CLI command and return its JSON object."""
    if not isinstance(session, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', session):
        raise ValueError('invalid_config')
    if type(timeout) is not int or not 1 <= timeout <= 60 or not args or any(not isinstance(a, str) or '\x00' in a for a in args):
        raise ValueError('invalid_agent_browser_command')
    command = ['agent-browser', '--session', session, '--pin-tab', '--json', *args]
    try:
        completed = runner(command, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ValueError('agent_browser_timeout') from exc
    if completed.returncode:
        raise ValueError('agent_browser_failed')
    try:
        response = json.loads(completed.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError('invalid_agent_browser_json') from exc
    if not isinstance(response, dict):
        raise ValueError('invalid_agent_browser_json')
    if response.get('success') is False or ('error' in response and response['error'] is not None):
        raise ValueError('agent_browser_failed')
    if response.get('success') is not True or 'data' not in response:
        raise ValueError('invalid_agent_browser_json')
    data = response['data']
    kind = args[:2]
    if args[0] == 'navigate' or kind in (('tab', 'list'), ('get', 'url')) or args[0] == 'find':
        if not isinstance(data, dict) or not isinstance(data.get('lifecycle'), dict):
            raise ValueError('invalid_agent_browser_json')
        if args[0] == 'navigate' and any(not isinstance(data.get(k), str) for k in ('targetId', 'title', 'url')):
            raise ValueError('invalid_agent_browser_json')
        if args[0] == 'find' and (not isinstance(data.get('clicked'), str) or not data['clicked']):
            raise ValueError('invalid_agent_browser_json')
        if kind == ('get', 'url') and not isinstance(data.get('url'), str):
            raise ValueError('invalid_agent_browser_json')
        if kind == ('tab', 'list') and (not isinstance(data.get('tabs'), list) or any(
                not isinstance(tab, dict) or not isinstance(tab.get('targetId'), str)
                or not isinstance(tab.get('url'), str) or type(tab.get('active')) is not bool for tab in data['tabs'])):
            raise ValueError('invalid_agent_browser_json')
    return response


def digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
    return hashlib.sha256(raw).hexdigest()


def collect_conversation_signature(row):
    return digest({key: row[key] for key in ('href', 'room', 'preview', 'time', 'badges')})


def _target_guard(session, target, expected_url, runner):
    tabs = agent_browser(session, 'tab', 'list', '--json', runner=runner)['data']['tabs']
    selected = [tab for tab in tabs if isinstance(tab, dict) and tab.get('targetId') == target]
    active = [tab for tab in tabs if isinstance(tab, dict) and tab.get('active') is True]
    if len(selected) != 1 or len(active) != 1 or active[0] is not selected[0] or selected[0].get('url') != expected_url:
        raise ValueError('tab_mismatch')
    current = agent_browser(session, 'get', 'url', runner=runner)['data']['url']
    if current != expected_url:
        raise ValueError('unexpected_location')


def _navigate(session, target, current_url, next_url, runner, timeout=40):  # > agent-browser's own 25 s load wait
    _target_guard(session, target, current_url, runner)
    try:
        data = agent_browser(session, 'navigate', next_url, runner=runner, timeout=timeout)['data']
    except ValueError as exc:
        # Heavy Reddit pages can miss agent-browser's 25 s 'load' wait after the URL already changed; the guard below decides.
        if str(exc) != 'agent_browser_failed' or next_url == current_url:  # same URL: the guard proves nothing
            raise
        try:
            _target_guard(session, target, next_url, runner)
        except ValueError:
            raise exc from None
        return
    if data['targetId'] != target or data['url'] != next_url:
        raise ValueError('unexpected_location')
    _target_guard(session, target, next_url, runner)


def _click(session, target, expected_url, *args, runner):
    _target_guard(session, target, expected_url, runner)
    agent_browser(session, *args, runner=runner)


def _eval(session, target, expected_url, script, runner, timeout=15):
    _target_guard(session, target, expected_url, runner)
    encoded = base64.b64encode(script.encode()).decode('ascii')
    data = agent_browser(session, 'eval', '-b', encoded, runner=runner, timeout=timeout)['data']
    if not isinstance(data, dict) or 'result' not in data or 'unserializable' in data:
        raise ValueError('invalid_agent_browser_json')
    return data['result']


# Read only the dropdown associated with the unique authenticated-header control.
_ACCOUNT_PROOF = r"""(async()=>{
  function inspect(){
    if(location.origin!=='https://www.reddit.com'||location.href!=='https://www.reddit.com/') return {};
    const buttons=document.querySelectorAll('#expand-user-drawer-button');
    if(buttons.length!==1) return {};
    const b=buttons[0], h=b.closest('rpl-dropdown');
    if(!h||!b.closest('header')) return {host_found:!!h,header_owned:false};
    let roots=[h], links=[], n=0;
    while(roots.length){
      const root=roots.pop();
      if(root.shadowRoot) roots.push(root.shadowRoot);
      for(const e of root.querySelectorAll('*')){
        if(++n>4000) throw Error('scope_bound');
        if(e.shadowRoot) roots.push(e.shadowRoot);
        if(e.localName==='a') links.push(e);
      }
    }
    const visible=e=>e.getClientRects().length>0&&getComputedStyle(e).visibility!=='hidden';
    const profile=links.filter(e=>((e.getAttribute('aria-label')||'')+' '+(e.textContent||'')).toLowerCase().includes('profile'));
    const exact=profile.filter(e=>{try{const u=new URL(e.getAttribute('href'),location.origin);return u.origin==='https://www.reddit.com'&&!u.username&&!u.password&&!u.search&&!u.hash&&u.pathname.startsWith('/user/')&&u.pathname.slice(6).toLowerCase()==='chimeraelixir/'}catch{return false}});
    return {host_found:true,host_tag:h.localName,header_owned:!!b.closest('header'),
      profile_controls:profile.length,visible_profile_controls:profile.filter(visible).length,
      expected_profile_matches:exact.length,visible_expected_profile_matches:exact.filter(visible).length};
  }
  let last;
  for(let i=0;i<80;i++){last=inspect();if(last.visible_profile_controls===1)return last;await new Promise(r=>setTimeout(r,100))}  // live: profile link can take >3 s to render
  return last;
})()"""


# Attributes of rendered comments only (no bodies). Scope: for a megathread permalink, the descendants of our own
# comment; for a post, everything in shreddit-comment-tree. Load-more markers in scope are clicked (<=3 rounds, 1.5 s
# settle each); markers outside scope are ignored; anything still unloaded in scope reports more:true (fail closed).
# Budget: readiness <=8 s + expansion <=4.5 s, inside the 30 s comment eval timeout.
_COMMENTS_JS = r"""(async()=>{
  const A=__ATTRS__;
  const OWN=__OWN__;
  const wait=ms=>new Promise(r=>setTimeout(r,ms));
  const root=()=>OWN?document.querySelector('shreddit-comment[thingid="'+OWN+'"]'):document.querySelector('shreddit-comment-tree');
  const partials=r=>r?[...r.querySelectorAll('faceplate-partial[src*="/more-comments/"]')]:[];
  const snap=()=>{
    const r=root();
    return {post:!!(r&&(OWN||document.querySelector('shreddit-post'))),  // the tree must exist in both scopes
      // ponytail: offsetParent drops Reddit's hidden "More replies" placeholder; a collapsed thread's real link would be missed too.
      more:!!r&&(partials(r).length>0||[...r.querySelectorAll('a[slot="more-comments-permalink"]')].some(a=>a.offsetParent!==null)),
      comments:(r?[...r.querySelectorAll('shreddit-comment')]:[]).map(e=>{
        const c=Object.fromEntries(Object.entries(A).map(([k,a])=>[k,e.getAttribute(a)]));
        return {...c,parent:c.parent||e.getAttribute('__POST__')};})};
  };
  let last=snap(),stable=0;
  for(let i=0;i<40&&!(last.post&&stable>=(last.comments.length?2:5));i++){  // <=8 s: live pages can take >3 s to render shreddit-post
    await wait(200);
    const cur=snap();
    stable=cur.comments.length===last.comments.length?stable+1:0;
    last=cur;
  }
  for(let i=0;i<3&&partials(root()).length;i++){
    partials(root()).forEach(p=>(p.querySelector('button')||p).click());
    await wait(1500);
    last=snap();
  }
  return last;
})()""".replace('__ATTRS__', json.dumps(COMMENT_ATTRS)).replace('__POST__', POST_ATTR)


def _comments_script(own):
    return _COMMENTS_JS.replace('__OWN__', json.dumps('t1_' + own if own else None))


def _comment_rows(data):
    """Validate one listing's eval result; anything unverifiable is incomplete (fail closed)."""
    if not isinstance(data, dict) or data.get('post') is not True or data.get('more') is not False or not isinstance(data.get('comments'), list):
        raise ValueError('incomplete_comment_rows')
    rows = {}
    for c in data['comments']:
        if (not isinstance(c, dict) or any(not isinstance(c.get(k), str) for k in COMMENT_ATTRS)
                or not re.fullmatch(r't1_[a-z0-9]+', c['id']) or not re.fullmatch(r't[13]_[a-z0-9]+', c['parent'])
                or not re.fullmatch(r'\S{1,64}', c['author']) or not re.fullmatch(r'\d+', c['depth'])):
            raise ValueError('incomplete_comment_rows')
        rows[c['id']] = c
    return rows


def _new_comments(session, target, requests, listings, known, runner, deadline=float('inf')):
    """Navigate each listing in order and return (new comments, signature); always ends back on `requests`."""
    here, new, got = requests, {}, None
    try:
        for url in listings:
            got = None
            if time.monotonic() > deadline:  # stay inside the watcher's 600 s cap so the tab is still restored below
                raise ValueError('comment_deadline')
            _navigate(session, target, here, url, runner, timeout=40)  # megathread pages load slowly
            here = url
            own = LISTING_RE.fullmatch(url).group(1)
            got = _eval(session, target, url, _comments_script(own), runner, timeout=30)  # readiness <=8 s + expansion <=4.5 s
            for c in _comment_rows(got).values():
                # USERNAME_RE: '[deleted]'/invalid authors can never be journaled, so a checked ACK could never clear them
                if c['author'].lower() not in SKIP_AUTHORS and USERNAME_RE.fullmatch(c['author']) and c['id'] not in known:
                    new[url, c['id']] = {'post_url': url, 'comment_id': c['id'], 'author': c['author'], 'parent_id': c['parent']}
        _navigate(session, target, here, requests, runner, timeout=40)
    except Exception as exc:
        flags = {k: got.get(k) for k in ('post', 'more')} if isinstance(got, dict) else None
        print(f'comment watch blocked at {here}: {type(exc).__name__}: {exc} {flags}', file=sys.stderr)
        if here != requests:
            try:  # best effort so the next tick still starts on an allowed URL
                _navigate(session, target, here, requests, runner, timeout=40)
            except Exception:
                pass
        raise ValueError('incomplete_comment_rows') from None
    new = [new[k] for k in sorted(new)]
    return new, digest([[c['post_url'], c['comment_id']] for c in new])


def _snapshot(session, target, url, runner, scope=None):
    _target_guard(session, target, url, runner)
    args = ['snapshot', '-i'] + (['-s', scope] if scope else [])
    data = agent_browser(session, *args, runner=runner)['data']
    if not isinstance(data, dict) or not isinstance(data.get('snapshot'), str) or not isinstance(data.get('refs'), dict):
        raise ValueError('invalid_agent_browser_json')
    refs = data['refs']
    if any(not isinstance(k, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', k) or not isinstance(v, dict)
           or not isinstance(v.get('role'), str) or not isinstance(v.get('name'), str) for k, v in refs.items()):
        raise ValueError('invalid_agent_browser_json')
    _target_guard(session, target, url, runner)
    return refs


def _get_native(session, target, url, kind, ref, runner):
    if kind not in ('attr', 'html') or not re.fullmatch(r'[A-Za-z0-9_-]+', ref):
        raise ValueError('invalid_agent_browser_command')
    _target_guard(session, target, url, runner)
    args = ['get', kind, '@' + ref] + (['href'] if kind == 'attr' else [])
    data = agent_browser(session, *args, runner=runner)['data']
    key = 'value' if kind == 'attr' else 'html'
    if not isinstance(data, dict) or not isinstance(data.get(key), str):
        raise ValueError('invalid_agent_browser_json')
    _target_guard(session, target, url, runner)
    return data[key]


class _RowHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.room = None
        self.text = {'last-message': [], 'last-message-time': [], 'badges': []}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'rs-room-icon':
            if self.room is not None or not attrs.get('room'):
                raise ValueError('invalid_buyer_row')
            self.room = attrs['room']
        classes = set((attrs.get('class') or '').split()) & self.text.keys()
        if tag not in {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}:
            self.stack.append((tag, classes))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        for key in set().union(*(classes for _, classes in self.stack)):
            self.text[key].append(data)


def _dm_row(session, target, url, ref, runner):
    href = _get_native(session, target, url, 'attr', ref, runner)
    parser = _RowHTML()
    parser.feed(_get_native(session, target, url, 'html', ref, runner))
    match = re.fullmatch(r'/(?:chat/)?room/([^/?#\\]+)', href)
    if match is None or not parser.room:
        raise ValueError('invalid_buyer_row')
    encoded = match.group(1)
    if re.search(r'%(?![0-9A-Fa-f]{2})', encoded):
        raise ValueError('invalid_buyer_row')
    try:
        href.encode('utf-8', errors='strict')
        decoded = unquote(encoded, errors='strict')
    except UnicodeError:
        raise ValueError('invalid_buyer_row') from None
    if decoded != parser.room or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in decoded):
        raise ValueError('invalid_buyer_row')
    return {'href': href, 'room': parser.room, 'preview': ''.join(parser.text['last-message']),
            'time': ''.join(parser.text['last-message-time']), 'badges': ''.join(parser.text['badges'])}


def _request_evidence(refs):
    values = list(refs.values())
    return {'identities': [v['name'] for v in values if v['role'] == 'link' and v['name'].startswith('from ')],
            'buttons': sum(v['role'] == 'button' and v['name'] == 'View Request' for v in values),
            'empty': any(v['role'] in ('heading', 'status') and v['name'] == 'No requests yet' for v in values),
            'additional': any(v['role'] == 'button' and v['name'].startswith('Additional requests') for v in values)}


def _allowed_url(value):
    try:
        url = urlsplit(value)
    except (TypeError, ValueError):
        return False
    return (url.scheme == 'https' and url.netloc == 'www.reddit.com' and not url.fragment
            and ((url.path in ALLOWED_PATHS and not url.query)
                 or bool(re.fullmatch(r'/r/[A-Za-z0-9_]+/comments/[A-Za-z0-9]+(?:/[A-Za-z0-9_-]+)?/?', url.path))))


def _database_users(db):
    if not db.is_absolute():
        raise ValueError('invalid_config')
    with closing(sqlite3.connect(':memory:')) as schema:
        schema.executescript(SCHEMA_SQL)
        required = {row[0]: {col[0] for col in schema.execute('select name from pragma_table_info(?)', (row[0],))}
                    for row in schema.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%'")}
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as con:
        con.execute('BEGIN')
        tables = {row[0] for row in con.execute("select name from sqlite_master where type='table'")}
        if any(table not in tables or not columns <= {col[0] for col in con.execute('select name from pragma_table_info(?)', (table,))}
               for table, columns in required.items()):
            raise ValueError('uninitialized_database')
        buyers = {}
        for canonical, name, state in con.execute('select canonical_username, display_username, control_state from buyers'):
            if (not isinstance(name, str) or not USERNAME_RE.fullmatch(name) or len(name) > 20
                    or not isinstance(canonical, str) or canonical != name.lower()
                    or not isinstance(state, str) or state not in CONTROL_STATES
                    or canonical in buyers):
                raise ValueError('invalid_buyer_state')
            buyers[canonical] = (name, state)
        expected = {name.lower() for (name,) in con.execute("select distinct b.display_username from buyers b join sources s on s.buyer_id=b.id where s.source_kind='dm_room'")}
    return buyers, expected


def _comment_config(config):
    """(listing urls, known comment ids) or None when comment watch is not configured."""
    if 'campaign' not in config:
        return None
    path = Path(config['campaign']) if isinstance(config['campaign'], str) else None
    if path is None or not path.is_absolute():
        raise ValueError('invalid_config')
    try:
        posts = json.loads(path.read_text(encoding='utf-8')).get('posts')
    except (OSError, ValueError, AttributeError):
        raise ValueError('invalid_config') from None
    urls = [p.get('url') if isinstance(p, dict) else None for p in posts] if isinstance(posts, list) else []
    if not urls or any(not isinstance(u, str) or not LISTING_RE.fullmatch(u) for u in urls):
        raise ValueError('invalid_config')
    with closing(sqlite3.connect(Path(config['database']).as_uri() + '?mode=ro', uri=True)) as con:
        known = {r[0] for r in con.execute("select target_id from sources where source_kind in ('public_target','public_reply') and substr(target_id,1,3)='t1_'")}
    return list(dict.fromkeys(urls)), known


def _verified_identities(value):
    if not isinstance(value, dict):
        raise ValueError('incomplete_request_rows')
    identities, buttons = value.get('identities'), value.get('buttons')
    if (not isinstance(identities, list) or not all(isinstance(x, str) and x.startswith('from ') for x in identities)
            or type(buttons) is not int or len(identities) != buttons or len(set(identities)) != len(identities)):
        raise ValueError('incomplete_request_rows')
    if identities and value.get('empty') is True:
        raise ValueError('incomplete_request_rows')
    if not identities and value.get('empty') is not True:
        raise ValueError('unverified_empty_requests')
    return sorted(identities)


def collect(config, runner=subprocess.run):
    """Return a gate-compatible observation; runner is a synthetic-test seam."""
    started = time.monotonic()
    result = {'status': 'blocked', 'account': None, 'inbox_verified': False, 'request_list_verified': False,
              'request_count': None, 'request_signature': None, 'monitored_usernames': [], 'conversations': []}
    try:
        if not isinstance(config, dict):
            raise ValueError('invalid_config')
        session, target, account = config.get('session'), config.get('target_id'), config.get('expected_account')
        db = Path(config.get('database', ''))
        if (not isinstance(session, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', session)
                or not isinstance(target, str) or not target or len(target) > 128 or account != 'ChimeraElixir'):
            raise ValueError('invalid_config')
        buyers, expected = _database_users(db)
        watch = _comment_config(config)
        tabs = agent_browser(session, 'tab', 'list', '--json', runner=runner)['data']['tabs']
        selected = [tab for tab in tabs if isinstance(tab, dict) and tab.get('targetId') == target]
        active = [tab for tab in tabs if isinstance(tab, dict) and tab.get('active') is True]
        if len(selected) != 1 or len(active) != 1 or active[0] is not selected[0] or not _allowed_url(selected[0].get('url')):
            raise ValueError('tab_mismatch')
        initial_url = selected[0]['url']
        _target_guard(session, target, initial_url, runner)
        home = 'https://www.reddit.com/'
        requests = 'https://www.reddit.com/chat/requests'
        _navigate(session, target, initial_url, home, runner)
        counts = ('profile_controls', 'visible_profile_controls', 'expected_profile_matches', 'visible_expected_profile_matches')
        def proven(proof):
            return (isinstance(proof, dict) and proof.get('host_found') is True
                    and proof.get('header_owned') is True and proof.get('host_tag') == 'rpl-dropdown'
                    and all(type(proof.get(key)) is int and proof[key] == 1 for key in counts))
        # live: a click before header hydration leaves the menu closed; one more click opens it (2 tries, then block).
        for _ in range(2):
            try:
                _click(session, target, home, 'find', 'role', 'button', 'click', '--name', 'Expand user menu', runner=runner)
            except ValueError as exc:  # live: the button can miss the 15 s budget on a slow page; that attempt just failed
                if str(exc) != 'agent_browser_timeout':
                    raise
                continue
            if proven(_eval(session, target, home, _ACCOUNT_PROOF, runner, timeout=30)):  # its own wait is ~8 s of DOM walks
                break
        else:
            raise ValueError('account_mismatch')
        result['account'] = account
        _navigate(session, target, home, requests, runner)
        def dm_links(refs):
            return [(ref, item['name'][17:]) for ref, item in refs.items()
                    if item['role'] == 'link' and item['name'].startswith('Direct chat with ')]
        # The DM list hydrates asynchronously: wait for two identical consecutive name lists.
        refs = _snapshot(session, target, requests, runner)
        for _ in range(HYDRATE_READS - 1):
            _sleep(1)
            previous, refs = refs, _snapshot(session, target, requests, runner)
            if [n for _, n in dm_links(previous)] == [n for _, n in dm_links(refs)]:
                break
        else:
            raise ValueError('incomplete_known_dm_coverage')
        ev = _request_evidence(refs)
        if ev['additional']:
            # ponytail: collapsed "Additional requests" unsupported; expand when it actually appears
            raise ValueError('incomplete_request_rows')
        identities = _verified_identities(ev)
        result['request_count'], result['request_signature'], result['request_list_verified'] = len(identities), digest(identities), True
        visible, seen, stale = {}, set(), 0
        for _ in range(SCROLL_ROUNDS):
            dm_refs = dm_links(refs)
            if not dm_refs:  # an empty DM snapshot is never end-of-list evidence
                raise ValueError('incomplete_known_dm_coverage')
            names, here = {n.lower() for _, n in dm_refs}, set()
            for ref, username in dm_refs:
                key = username.lower()
                if key not in buyers:
                    continue
                if key in here:
                    raise ValueError('invalid_buyer_row')
                here.add(key)
                if key not in visible:  # refs are transient: read the row now
                    row = _dm_row(session, target, requests, ref, runner)
                    visible[key] = {'username': buyers[key][0], 'signature': collect_conversation_signature(row), 'ticket_related': True,
                                    'last_from_us': row['preview'].strip().startswith('You:'),  # live preview prefix when we spoke last
                                    'automation_allowed': buyers[key][1] in ('bot_active', 'awaiting_buyer')}
            stale = 0 if names - seen else stale + 1
            seen |= names
            if len(seen) > 200:
                raise ValueError('incomplete_known_dm_coverage')
            if stale == 2:
                break
            _target_guard(session, target, requests, runner)
            agent_browser(session, 'scrollintoview', '@' + dm_refs[-1][0], runner=runner)
            _sleep(0.8)
            refs = _snapshot(session, target, requests, runner)
        else:
            raise ValueError('incomplete_known_dm_coverage')
        result['monitored_usernames'] = sorted({buyers[k][0] for k in expected | set(visible)}, key=str.lower)
        result['conversations'] = sorted(visible.values(), key=lambda item: item['username'].lower())
        result['inbox_verified'] = True
        if not expected <= visible.keys():
            raise ValueError('incomplete_known_dm_coverage')
        if watch:
            result['new_comments'], result['comments_signature'] = _new_comments(session, target, requests, *watch, runner, started + COMMENT_DEADLINE)
        result['status'], result['coverage'] = 'ok', 'ui_scrolled_to_end'
    except Exception as exc:
        reason = str(exc)
        result['reason'] = reason if reason in SAFE_REASONS else 'access_or_database_error'
    return result


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        config = json.loads(args.config.read_text(encoding='utf-8'))
        if not isinstance(config, dict):
            raise ValueError('invalid_config')
        output = Path(config['output'])
        if not output.is_absolute() or not output.parent.is_dir():
            raise ValueError('invalid_config')
        result = collect(config)
        os.chmod(output.parent, 0o700)
        fd, tmp = tempfile.mkstemp(prefix='.inbox-observation-', dir=output.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(result, f, sort_keys=True, separators=(',', ':'))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, output)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except Exception:
        result = {'status': 'blocked', 'reason': 'invalid_config_or_output'}
    print(json.dumps(result, sort_keys=True, separators=(',', ':')))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
