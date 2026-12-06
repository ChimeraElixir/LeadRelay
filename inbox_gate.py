"""Local, transport-independent inbox wake gate; never sends or releases holds."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from buyer_context import USERNAME_RE, CONTROL_STATES
SOURCES = ('main_requests', 'additional_requests', 'known_dms', 'notifications', 'owned_comments')
OPTIONAL = ('request_signature', 'full_scan_epoch', 'comments_signature')
HEX = re.compile(r"[0-9a-f]{64}\Z")


def valid_name(value):
    return isinstance(value, str) and USERNAME_RE.fullmatch(value) is not None


def observation(data, expected_account=None):
    if isinstance(data, dict) and 'schema_version' in data:
        if type(data['schema_version']) is not int or data['schema_version'] not in (1, 2):
            raise ValueError('invalid schema version')
        if data['schema_version'] == 2:
            return observation_v2(data, expected_account)
    if not isinstance(data, dict) or data.get('status') not in ('ok', 'blocked'):
        raise ValueError('invalid observation')
    if data['status'] == 'blocked':
        return None
    if (data.get('account') != 'ChimeraElixir' or data.get('request_list_verified') is not True
            or data.get('inbox_verified') is not True or type(data.get('request_count')) is not int
            or data['request_count'] < 0):
        raise ValueError('unverified observation')
    names = data.get('monitored_usernames')
    rows = data.get('conversations')
    if not isinstance(names, list) or not names or not all(valid_name(x) for x in names) or not isinstance(rows, list):
        raise ValueError('invalid collection')
    monitored = {x.lower() for x in names}
    if len(monitored) != len(names):
        raise ValueError('duplicate username')
    found = {}
    for row in rows:
        if not isinstance(row, dict) or not valid_name(row.get('username')):
            raise ValueError('invalid conversation')
        key = row['username'].lower()
        if (key not in monitored or key in found or not isinstance(row.get('signature'), str)
                or not row['signature'].strip() or type(row.get('ticket_related')) is not bool
                or type(row.get('automation_allowed')) is not bool
                or type(row.get('last_from_us', False)) is not bool):
            raise ValueError('invalid conversation')
        found[key] = {k: row[k] for k in ('signature', 'ticket_related', 'automation_allowed')}
    for key in OPTIONAL:
        if key in data and (not isinstance(data[key], str) or not data[key].strip()):
            raise ValueError('invalid optional field')
    optional = {k: data[k] for k in OPTIONAL if k in data}
    if 'new_comments' in data:  # ids only; lets the gate tell "handled comments left" from "new comment arrived"
        items = data['new_comments']
        if not isinstance(items, list) or not all(isinstance(c, dict) and nonempty(c.get('comment_id')) for c in items):
            raise ValueError('invalid new comments')
        optional['comment_ids'] = sorted({c['comment_id'] for c in items})
    return data['request_count'], found, optional


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def observation_v2(data, expected_account):
    if not valid_name(expected_account) or data.get('account') != expected_account:
        raise ValueError('untrusted account')
    if data.get('status') not in ('ok', 'blocked'):
        raise ValueError('invalid status')
    if data['status'] == 'blocked':
        return None
    if (not all(nonempty(data.get(k)) for k in ('run_id', 'observed_at', 'request_signature', 'full_scan_epoch'))
            or type(data.get('request_count')) is not int or data['request_count'] < 0):
        raise ValueError('invalid provenance')
    names, rows = data.get('monitored_usernames'), data.get('conversations')
    if not isinstance(names, list) or not all(valid_name(n) for n in names) or not isinstance(rows, list):
        raise ValueError('invalid conversations')
    monitored = {n.lower() for n in names}
    if len(monitored) != len(names):
        raise ValueError('duplicate name')
    found = {}
    for row in rows:
        if not isinstance(row, dict) or not valid_name(row.get('username')):
            raise ValueError('invalid row')
        name = row['username'].lower()
        control = row.get('control_state')
        if (name not in monitored or name in found or not nonempty(row.get('signature'))
                or type(row.get('ticket_related')) is not bool or type(row.get('automation_allowed')) is not bool
                or control not in CONTROL_STATES
                or row['automation_allowed'] != (control in ('bot_active', 'awaiting_buyer'))):
            raise ValueError('invalid row')
        found[name] = {k: row[k] for k in ('signature', 'ticket_related', 'automation_allowed', 'control_state')}
    coverage, sources = data.get('coverage'), data.get('source_items')
    if not isinstance(coverage, dict) or set(coverage) != set(SOURCES) or not isinstance(sources, dict) or set(sources) != set(SOURCES):
        raise ValueError('invalid sources')
    canonical = {}
    for source in SOURCES:
        cover, items = coverage[source], sources[source]
        if (not isinstance(cover, dict) or cover.get('status') not in ('checked', 'blocked', 'incomplete')
                or type(cover.get('complete')) is not bool or cover.get('context') != source):
            raise ValueError('invalid coverage')
        if cover['status'] != 'checked' or not cover['complete']:
            return None
        if not isinstance(items, list):
            raise ValueError('invalid source items')
        pairs = {}
        for item in items:
            if (not isinstance(item, dict) or not nonempty(item.get('native_id'))
                    or not nonempty(item.get('signature')) or item['native_id'] in pairs):
                raise ValueError('invalid source item')
            pairs[item['native_id']] = item['signature']
        canonical[source] = dict(sorted(pairs.items()))
    targets = data.get('pending_targets')
    if (not isinstance(targets, list) or len(targets) > 10000 or not all(nonempty(x) for x in targets)
            or len(set(targets)) != len(targets)):
        raise ValueError('invalid targets')
    return {'request_count': data['request_count'], 'conversations': found,
            'request_signature': data['request_signature'], 'full_scan_epoch': data['full_scan_epoch'],
            'source_items': canonical, 'pending_targets': sorted(targets)}


def load_state(path):
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    if isinstance(state, dict) and type(state.get('version')) is int and state['version'] == 2:
        validate_state_v2(state)
        return state
    if (not isinstance(state, dict) or not {'version', 'request_count', 'conversations', 'pending'} <= set(state)
            or set(state) - {'version', 'request_count', 'conversations', 'pending', 'comment_ids', *OPTIONAL}
            or type(state['version']) is not int or state['version'] != 1
            or type(state['request_count']) is not int or state['request_count'] < 0
            or not isinstance(state['conversations'], dict)
            or not (state['pending'] is None or isinstance(state['pending'], str) and HEX.fullmatch(state['pending']))):
        raise ValueError('invalid state')
    for key in OPTIONAL:
        if key in state and (not isinstance(state[key], str) or not state[key].strip()):
            raise ValueError('invalid state')
    if 'comment_ids' in state and (not isinstance(state['comment_ids'], list) or not all(nonempty(x) for x in state['comment_ids'])):
        raise ValueError('invalid state')
    for name, row in state['conversations'].items():
        if (not valid_name(name) or name != name.lower() or not isinstance(row, dict)
                or set(row) != {'signature', 'ticket_related', 'automation_allowed'}
                or not isinstance(row['signature'], str) or not row['signature'].strip()
                or type(row['ticket_related']) is not bool or type(row['automation_allowed']) is not bool):
            raise ValueError('invalid state')
    return state


def validate_state_v2(state):
    required = {'version', 'account', 'request_count', 'request_signature', 'full_scan_epoch',
                'conversations', 'source_items', 'pending_targets', 'pending'}
    if (set(state) != required or not valid_name(state['account'])
            or type(state['request_count']) is not int or state['request_count'] < 0
            or not nonempty(state['request_signature']) or not nonempty(state['full_scan_epoch'])
            or not isinstance(state['conversations'], dict)
            or not (state['pending'] is None or isinstance(state['pending'], str) and HEX.fullmatch(state['pending']))):
        raise ValueError('invalid v2 state')
    targets = state['pending_targets']
    if not isinstance(targets, list) or not all(nonempty(x) for x in targets) or len(set(targets)) != len(targets):
        raise ValueError('invalid targets')
    sources = state['source_items']
    if not isinstance(sources, dict) or set(sources) != set(SOURCES):
        raise ValueError('invalid sources')
    for items in sources.values():
        if not isinstance(items, dict) or not all(nonempty(k) and nonempty(v) for k, v in items.items()):
            raise ValueError('invalid sources')
    for name, row in state['conversations'].items():
        if (not valid_name(name) or name != name.lower() or not isinstance(row, dict)
                or set(row) not in ({'signature', 'ticket_related', 'automation_allowed', 'legacy_v1'},
                                    {'signature', 'ticket_related', 'automation_allowed', 'control_state'})
                or ('legacy_v1' in row and row['legacy_v1'] is not True)
                or not nonempty(row.get('signature')) or type(row.get('ticket_related')) is not bool
                or type(row.get('automation_allowed')) is not bool):
            raise ValueError('invalid conversation')
        if 'control_state' in row and (row['control_state'] not in CONTROL_STATES
                or row['automation_allowed'] != (row['control_state'] in ('bot_active', 'awaiting_buyer'))):
            raise ValueError('invalid control state')


def save(path, state):
    fd, tmp = tempfile.mkstemp(prefix='.inbox-gate-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(state, f, sort_keys=True, separators=(',', ':'))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def result(status, wake=False, pending=None, reasons=()):
    return {'status': status, 'wakeAgent': wake, 'pending_fingerprint': pending, 'reasons': list(reasons)}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('--state', required=True, type=Path)
    parser.add_argument('--expected-account')
    parser.add_argument('--bootstrap', action='store_true')
    parser.add_argument('--migrate', action='store_true')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--observation', type=Path)
    mode.add_argument('--ack')
    args = parser.parse_args()
    try:
        # ponytail: one lock per state; split only if independent state is introduced.
        with open(str(args.state) + '.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return run(args)
    except OSError:
        print(json.dumps(result('BLOCKED', reasons=['invalid_input_or_state'])))
        return 1


def run(args):
    try:
        state = load_state(args.state)
        if args.ack is not None:
            if (state is None or state['pending'] is None or args.ack != state['pending']
                    or (state['version'] == 2 and (not valid_name(args.expected_account) or args.expected_account != state['account']))
                    or args.bootstrap or args.migrate):
                raise ValueError('stale acknowledgement')
            state['pending'] = None
            save(args.state, state)
            out = result('OK', reasons=['acknowledged'])
        else:
            if args.observation.resolve() == args.state.resolve():
                raise ValueError('observation and state must differ')
            data = json.loads(args.observation.read_text(encoding='utf-8'))
            observed = observation(data, args.expected_account)
            if observed is None:
                out = result('BLOCKED', reasons=['collector_blocked'])
            elif type(data.get('schema_version')) is int and data['schema_version'] == 2:
                if not isinstance(observed, dict):
                    raise ValueError('invalid v2 observation')
                if state is None:
                    if not args.bootstrap or args.migrate:
                        raise ValueError('bootstrap required')
                    state = {'version': 2, 'account': args.expected_account, 'pending': None, **observed}
                    changed = True
                elif state['version'] == 1:
                    if not args.migrate or args.bootstrap or args.expected_account != 'ChimeraElixir':
                        raise ValueError('migration required')
                    observed['conversations'] = {
                        **{name: {**row, 'legacy_v1': True} for name, row in state['conversations'].items()},
                        **observed['conversations']}
                    state = {'version': 2, 'account': args.expected_account, 'pending': state['pending'], **observed}
                    changed = True
                else:
                    if args.bootstrap or args.migrate or state['account'] != args.expected_account:
                        raise ValueError('invalid state or account')
                    changed = (any(state[key] != observed[key] for key in ('request_count', 'request_signature', 'source_items', 'full_scan_epoch'))
                               or any(state['conversations'].get(name) != row for name, row in observed['conversations'].items()))
                    observed['conversations'] = {**state['conversations'], **observed['conversations']}
                    targets = sorted(set(state['pending_targets']) | set(observed['pending_targets']))
                    changed = changed or targets != state['pending_targets']
                    observed['pending_targets'] = targets
                    state.update(observed)
                if changed:
                    payload = json.dumps(state, sort_keys=True, separators=(',', ':')).encode()
                    state['pending'] = hashlib.sha256(os.urandom(32) + payload).hexdigest()
                save(args.state, state)
                out = result('OK', bool(state['pending']), state['pending'], ['pending_handling'] if state['pending'] else [])
            else:
                if state is not None and state['version'] != 1:
                    raise ValueError('v2 state requires v2 observation')
                count, rows, optional = observed
                first = state is None
                if first:
                    state = {'version': 1, 'request_count': count, 'conversations': {}, 'pending': None}
                old = state['conversations']
                ours = {r['username'].lower() for r in data['conversations'] if r.get('last_from_us') is True}  # we spoke last: record, don't wake
                changed = any((name not in old or old[name]['signature'] != row['signature']) and name not in ours for name, row in rows.items())
                request_changed = not first and ((count != state['request_count'] and count > 0)
                                  or ('request_signature' in optional and optional['request_signature'] != state.get('request_signature')))
                periodic = not first and 'full_scan_epoch' in optional and optional['full_scan_epoch'] != state.get('full_scan_epoch')
                comments_changed = not first and 'comments_signature' in optional and optional['comments_signature'] != state.get('comments_signature')
                if comments_changed and 'comment_ids' in optional:  # shrinking to handled/removed comments is not news
                    comments_changed = bool(set(optional['comment_ids']) - set(state.get('comment_ids', ())))
                reasons = []
                if first: reasons.append('initial_observation')
                if changed and not first: reasons.append('conversation_changed')
                if request_changed: reasons.append('requests_changed')
                if periodic: reasons.append('periodic_full_scan')
                if comments_changed: reasons.append('comments_changed')
                old.update(rows)  # Disappearance is not evidence of a read or completion.
                if any(not r['automation_allowed'] for r in old.values()): reasons.append('holds_present')
                state['request_count'] = count
                state.update(optional)
                if first or changed or request_changed or periodic or comments_changed:
                    # Random nonce: a later identical state must not revive an already-acked (or superseded) token.
                    payload = json.dumps(state, sort_keys=True, separators=(',', ':')).encode()
                    state['pending'] = hashlib.sha256(os.urandom(32) + payload).hexdigest()
                if state['pending']: reasons.append('pending_handling')
                save(args.state, state)
                out = result('OK', bool(state['pending']), state['pending'], reasons)
        print(json.dumps(out, sort_keys=True, separators=(',', ':')))
        return 0
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        print(json.dumps(result('BLOCKED', reasons=['invalid_input_or_state']), sort_keys=True, separators=(',', ':')))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
