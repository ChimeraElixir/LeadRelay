"""No-LLM local watcher; collection failure never advances the gate."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
from pathlib import Path
import subprocess
import sys
import time

from inbox_gate import HEX, load_state, observation as validate_observation, save, valid_name
from buyer_context import CONTROL_STATES, HOLD_STATES
from inbox_collect import SAFE_REASONS, _database_users

KEYS = ('preflight_script', 'collector_script', 'collector_config', 'gate_script', 'observation', 'state', 'health')
# Collector reasons are fixed constants (no page/buyer text); anything else is reported as 'unknown'.
REASONS = SAFE_REASONS | {'access_or_database_error', 'invalid_config_or_output', 'unknown', 'browser_busy',
                          'tab_hidden', 'tab_verify_failed', 'connect_failed', 'invalid_tab_id', 'devtools_port_invalid'}  # + browser_heal's own
# Dispositions the agent journals (`disposition` in a journal entry or in `record` facts); unknown_send never completes.
ALLOWED = frozenset({'handled', 'verified_replied', 'verified_accepted_awaiting_reply', 'awaiting_buyer',
                     'excluded_with_evidence', 'suppressed_owner_hold', 'blocked', 'needs_owner'})
ID_KEYS = ('target_id', 'target', 'thingid', 'comment_id', 'request_event_id')  # journal fields that carry a native comment/request id
KINDS = ('conversations', 'comments', 'requests')
COUNTS = ('buyers_total', 'sources_total', 'records_total', 'events_total', 'pending_items_total', 'skipped_without_username')


def invoke(cmd, timeout=30, **kwargs):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kwargs)
    if p.returncode:
        raise ValueError('process failed')
    value = json.loads(p.stdout)
    if not isinstance(value, dict):
        raise ValueError('not an object')
    return value


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


class BrowserBusy(Exception):
    pass


class AckIncomplete(Exception):
    def __init__(self, incomplete):
        super().__init__('ack incomplete')
        self.incomplete = incomplete  # ids/usernames only, never message text


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _readonly(database):
    return closing(sqlite3.connect(Path(database).as_uri() + '?mode=ro', uri=True))


def _mark(database):
    with _readonly(database) as con:
        return con.execute('select coalesce(max(id), 0) from source_records').fetchone()[0]


def _items(prior, obs):
    """Actionable items of `obs` against the previous gate state: changed automatable conversations, new comments, changed requests."""
    items = {kind: set() for kind in KINDS}
    if prior is None or (prior['version'] == 2) != (obs.get('schema_version') == 2):  # first observation / v1->v2 migration is a baseline, not a list of replies owed
        return items
    items['conversations'] = {row['username'].lower() for row in obs['conversations'] if row['automation_allowed'] and not row.get('last_from_us')
                              and prior['conversations'].get(row['username'].lower(), {}).get('signature') != row['signature']}
    items['comments'] = {c['comment_id'] for c in obs.get('new_comments', ())}
    if prior['version'] == 2:  # v1 observations carry no request identities
        for source in ('main_requests', 'additional_requests'):
            known = prior['source_items'][source]
            items['requests'] |= {i['native_id'] for i in obs['source_items'][source] if known.get(i['native_id']) != i['signature']}
    return items


def _read_manifest(path):
    """None when absent (token from before manifests); ValueError when present but not intact."""
    try:
        data = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_json_object)
    except FileNotFoundError:
        return None
    items = data.get('items') if isinstance(data, dict) else None
    if (not isinstance(items, dict) or set(items) != set(KINDS) or not isinstance(data.get('observation'), dict)
            or not isinstance(data.get('database'), str) or not isinstance(data.get('token'), str) or not HEX.fullmatch(data['token'])
            or not all(isinstance(v, dict) and all(type(m) is int for m in v.values()) for v in items.values())
            or data.get('sha256') != _digest({k: v for k, v in data.items() if k != 'sha256'})):
        raise ValueError('invalid manifest')
    return data


def _incomplete(manifest):
    """{'missing'|'unknown_send': {kind: [ids]}} for items without an allowed disposition journaled after they were bound; {} = complete."""
    if not any(manifest['items'].values()):
        return {}
    rows = []
    with _readonly(manifest['database']) as con:
        control = dict(con.execute('select canonical_username, control_state from buyers'))
        low = min((m for kind in manifest['items'].values() for m in kind.values()), default=0)
        for rid, user, raw in con.execute('select s.id, b.canonical_username, s.raw_json from source_records s join buyers b on b.id = s.buyer_id where s.id > ? order by s.id', (low,)):
            payload = json.loads(raw)
            facts = payload.get('facts') if isinstance(payload, dict) else None
            value = payload.get('disposition', facts.get('disposition') if isinstance(facts, dict) else None) if isinstance(payload, dict) else None
            if isinstance(value, str):
                rows.append((rid, user, value.strip().lower(), {payload[k] for k in ID_KEYS if isinstance(payload.get(k), str)}))
    found = {'missing': {}, 'unknown_send': {}}
    for kind, items in manifest['items'].items():
        for key, mark in sorted(items.items()):
            value = next((v for rid, user, v, ids in reversed(rows) if rid > mark and (user == key if kind == 'conversations' else key in ids)), None)
            if value == 'unknown_send':
                found['unknown_send'].setdefault(kind, []).append(key)
            elif value not in ALLOWED and not (kind == 'conversations' and control.get(key) in HOLD_STATES):  # a hold is itself the disposition
                found['missing'].setdefault(kind, []).append(key)
    return {bucket: ids for bucket, ids in found.items() if ids}


def _checked(state_path, ack):
    """Proof for ACK: the token's own manifest must be fully dispositioned. Tokens issued before manifests existed ack as legacy_unchecked."""
    state = load_state(state_path)
    manifest = _read_manifest(Path(str(state_path) + '.pending.json')) if state is not None and state['pending'] == ack else None
    if manifest is None or manifest['token'] != ack:
        return {'legacy_unchecked': True}
    incomplete = _incomplete(manifest)
    if incomplete:
        raise AckIncomplete(incomplete)
    return {'checked': True, 'checked_items': {kind: len(ids) for kind, ids in manifest['items'].items()},
            **({'unchecked_requests': manifest['unchecked_requests']} if manifest['unchecked_requests'] else {})}


def _browser_lock(path):
    """Held around heal+collect only (never gate save/ack). Manual browser work should hold the same lock:
    `flock runtime/browser.lock <cmd>`."""
    # ponytail: single non-blocking lock, no queue/lease; add a bounded wait only if busy ticks become frequent.
    lock = open(path, 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise BrowserBusy from None
    return lock  # closing the file releases the flock


def _fingerprint(stage, error_type, reason=None):
    labels = [stage, error_type, 'watcher'] + ([reason] if reason else [])  # no reason: legacy fingerprint
    return hashlib.sha256(json.dumps(labels, separators=(',', ':')).encode()).hexdigest()


PLAIN = {  # reason -> (what happened, what the owner does)
    'incomplete_known_dm_coverage': ("Reddit's chat list didn't finish loading (retried once).", 'Nothing. It checks again in 15 min.'),
    'account_mismatch': ('The wrong Reddit account is logged in.', 'Log the bot browser back into u/ChimeraElixir.'),
    'browser_busy': ('The Reddit browser was busy.', 'Nothing. It checks again in 15 min.'),
    'connect_failed': ("Can't reach the bot browser.", 'Check the tixseller-cheap browser is running.'),
    'tab_hidden': ('The Reddit tab is missing or hidden.', 'Open the Reddit chat tab in the bot browser.'),
}


def _alert_text(stage, reason):
    what, todo = PLAIN.get(reason, (f'The {stage} step stopped ({reason or "unknown reason"}).', 'Nothing yet. Tell Hermes if this repeats.'))
    return f'⚠️ Ticket bot skipped a check\n\n{what}\nNothing was sent to buyers.\n\n👉 You: {todo}'


def _blocker_alert(settings, outcome):
    """Record and send one blocker alert; outcome None = the watcher recovered, so re-arm sent incidents."""
    state_path = settings['state']
    try:
        with open(str(state_path) + '.lock', 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 'busy'
            info = state_path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return 'storageblocked'
            state = json.loads(state_path.read_text(encoding='utf-8'), object_pairs_hook=_unique_json_object)
            if (not isinstance(state, dict) or set(state) != {'version', 'target', 'incidents'}
                    or type(state['version']) is not int or state['version'] != 1
                    or state['target'] != settings['target'] or not isinstance(state['incidents'], dict)):
                return 'storageblocked'
            for key, row in state['incidents'].items():
                if (not isinstance(key, str) or not HEX.fullmatch(key) or not isinstance(row, dict)
                        or row.get('status') not in ('pending', 'sent', 'unknown')
                        or row.get('fingerprint') != key
                        or row.get('stage') not in ('preflight', 'browser', 'collector', 'gate')
                        or not isinstance(row.get('type'), str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', row['type'])
                        or row.get('reason', 'unknown') not in REASONS
                        or set(row) != ({'status', 'fingerprint', 'stage', 'type', 'receipt'} if row.get('status') == 'sent'
                                        else {'status', 'fingerprint', 'stage', 'type'}) | ({'reason'} if 'reason' in row else set())):
                    return 'storageblocked'
                if key != _fingerprint(row['stage'], row['type'], row.get('reason')):
                    return 'storageblocked'
                if row['status'] == 'sent':
                    receipt = row['receipt']
                    if (not isinstance(receipt, dict) or set(receipt) != {'platform', 'chat_id', 'message_id'}
                            or receipt['platform'] != 'telegram' or receipt['chat_id'] != settings['target'][9:]
                            or not isinstance(receipt['message_id'], str)
                            or not re.fullmatch(r'[0-9]+', receipt['message_id']) or int(receipt['message_id']) <= 0):
                        return 'storageblocked'
            if outcome is None:  # sent incidents are resolved; pending/unknown stay reserved (no blind retry)
                sent = [key for key, row in state['incidents'].items() if row['status'] == 'sent']
                for key in sent:
                    del state['incidents'][key]
                if sent:
                    save(state_path, state)
                    _sync_directory(state_path.parent)
                return 'rearmed' if sent else 'not_applicable'
            stage, error_type, reason = outcome['error_stage'], outcome['error_type'], outcome.get('error_reason')
            fingerprint = _fingerprint(stage, error_type, reason)
            if fingerprint in state['incidents']:
                return 'deduplicated'
            extra = {'reason': reason} if reason else {}
            state['incidents'][fingerprint] = {'status': 'pending', 'fingerprint': fingerprint,
                                                'stage': stage, 'type': error_type, **extra}
            save(state_path, state)
            # The directory entry must be durable before transport can run.
            _sync_directory(state_path.parent)
            save(settings['report'], {'stage': stage, 'type': error_type, **extra, 'checked_at': outcome['checked_at']})
            cmd = ['hermes', 'send', '--to', settings['target'], _alert_text(stage, reason), '--json']
            receipt = None
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
                payload = json.loads(proc.stdout, object_pairs_hook=_unique_json_object)
                chat = payload.get('chat_id')
                message = payload.get('message_id')
                if (proc.returncode == 0 and payload.get('success') is True
                        and payload.get('skipped', False) is False and payload.get('platform') == 'telegram'
                        and type(chat) is str and chat == settings['target'][9:]
                        and isinstance(message, str) and re.fullmatch(r'[0-9]+', message) and int(message) > 0
                        and not payload.get('error')):
                    receipt = {'platform': 'telegram', 'chat_id': chat, 'message_id': message}
            except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
                pass
            row = state['incidents'][fingerprint]
            row['status'] = 'sent' if receipt else 'unknown'
            if receipt:
                row['receipt'] = receipt
            try:
                save(state_path, state)
                _sync_directory(state_path.parent)
            except OSError:
                return 'unknown'
            return row['status']
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return 'storageblocked'


def _error_type(exc):
    name = type(exc).__name__
    return name if re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', name) else 'Exception'


def check(config_path, ack, bootstrap=False, *, migrate=False, initialize_alerts=False):
    os.umask(0o077)
    health = None
    protected = []
    alerts = None
    all_paths = []
    stage = 'config'
    out = None
    reason = None
    try:
        config_path = Path(config_path).resolve()
        protected.append(config_path)
        config = json.loads(config_path.read_text(encoding='utf-8'))
        if not isinstance(config, dict):
            raise ValueError('config object required')
        v2 = 'schema_version' in config
        if (v2 and (type(config['schema_version']) is not int or config['schema_version'] != 2)):
            raise ValueError('invalid schema version')
        if (v2 and not valid_name(config.get('expected_account'))) or any(k in config for k in ('bootstrap', 'migrate', 'initialize_alerts', 'init_alerts')):
            raise ValueError('invalid account or mode')
        if initialize_alerts and (ack is not None or bootstrap or migrate or 'alerts' not in config):
            raise ValueError('invalid alert initialization mode')
        if (bootstrap or migrate) and (not v2 or ack is not None or (bootstrap and migrate)):
            raise ValueError('invalid initialization mode')
        for key in KEYS:
            value = config.get(key)
            if key != 'health' and isinstance(value, str) and value and '\x00' not in value and Path(value).is_absolute():
                protected.append(Path(value).resolve())
        paths = {}
        for key in KEYS:
            value = config.get(key)
            if not isinstance(value, str) or not value.strip() or '\x00' in value or not Path(value).is_absolute():
                raise ValueError('invalid path')
            paths[key] = Path(value).resolve()
        if v2:
            collector = json.loads(paths['collector_config'].read_text(encoding='utf-8'))
            if not isinstance(collector, dict) or collector.get('expected_account') != config['expected_account']:
                raise ValueError('invalid collector account')
            for key in ('database', 'output'):
                value = collector.get(key)
                if not isinstance(value, str) or not value.strip() or '\x00' in value or not Path(value).is_absolute():
                    raise ValueError('invalid collector path')
            database = Path(collector['database']).resolve()
            protected.append(database)
            if Path(collector['output']).resolve() != paths['observation']:
                raise ValueError('invalid collector output')
        alerts = config.get('alerts')
        if 'alerts' in config:
            if (not isinstance(alerts, dict) or set(alerts) != {'target', 'state', 'report'}
                    or not isinstance(alerts['target'], str) or not re.fullmatch(r'telegram:[0-9]+', alerts['target'])
                    or int(alerts['target'][9:]) <= 0):
                raise ValueError('invalid alerts')
            alerts = dict(alerts)
            for key in ('state', 'report'):
                value = alerts[key]
                if not isinstance(value, str) or not value.strip() or '\x00' in value or not Path(value).is_absolute():
                    raise ValueError('invalid alert path')
                alerts[key] = Path(value).resolve()
        browser_lock = paths['state'].with_name('browser.lock')  # shared with manual browser work: `flock runtime/browser.lock <cmd>`
        manifest_path = Path(str(paths['state']) + '.pending.json').resolve()  # private: binds the pending token to its observation
        all_paths = [config_path, *paths.values(), Path(str(paths['state']) + '.lock').resolve(), Path(str(paths['state']) + '.poll.lock').resolve(), browser_lock, manifest_path]
        if alerts is not None:
            all_paths += [alerts['state'], alerts['report'], Path(str(alerts['state']) + '.lock').resolve()]
        if v2:
            all_paths.append(database)
        if len(set(all_paths)) != len(all_paths):
            raise ValueError('colliding paths')
        for i, path in enumerate(all_paths):
            for other in all_paths[:i]:
                if path.exists() and other.exists() and os.path.samefile(path, other):
                    raise ValueError('colliding files')
        minutes = config.get('full_scan_minutes', 60)
        if type(minutes) is not int or minutes <= 0:
            raise ValueError('invalid interval')
        account = config['expected_account'] if v2 else None
        if initialize_alerts:
            with open(alerts['state'], 'x', encoding='utf-8') as file:
                json.dump({'version': 1, 'target': alerts['target'], 'incidents': {}}, file)
                file.flush()
                os.fsync(file.fileno())
            _sync_directory(alerts['state'].parent)
            return {'status': 'TIXSELLER_CONTEXT_READY', 'wakeAgent': False, 'alert': 'initialized'}, 0
        health = paths['health']
        protected.extend(p for p in all_paths if p != health)
        # ponytail: serialize whole poll per state; separate state files if throughput matters.
        with open(str(paths['state']) + '.poll.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            stage = 'gate' if ack is not None else 'preflight'
            if ack is not None:
                if v2:
                    state = load_state(paths['state'])
                    if state is None or state['version'] != 2 or state['account'] != account:
                        raise ValueError('unbound state')
                completion = _checked(paths['state'], ack)  # raises AckIncomplete before the gate can clear anything
                cmd = [sys.executable, str(paths['gate_script']), '--state', str(paths['state']), '--ack', ack]
                if account is not None:
                    cmd += ['--expected-account', account]
                gate = invoke(cmd)
                if gate.get('status') != 'OK' or gate.get('reasons') != ['acknowledged']:
                    raise ValueError('ack failed')
                out = {'status': 'TIXSELLER_CONTEXT_READY', 'wakeAgent': False, 'reasons': ['acknowledged'], **completion}
            else:
                pre = invoke([sys.executable, str(paths['preflight_script'])])
                if (pre.get('status') != 'TIXSELLER_CONTEXT_READY' or not isinstance(pre.get('database'), str)
                        or any(type(pre.get(k)) is not int or pre[k] < 0 for k in COUNTS)
                        or not isinstance(pre.get('actionable_holds'), list)):
                    raise ValueError('preflight invalid')
                if v2 and ('\x00' in pre['database'] or not Path(pre['database']).is_absolute()
                           or Path(pre['database']).resolve() != database):
                    raise ValueError('preflight database mismatch')
                holds = []
                for hold in pre['actionable_holds']:
                    if (not isinstance(hold, dict) or not valid_name(hold.get('canonical_username'))
                            or hold.get('control_state') not in CONTROL_STATES
                            or type(hold.get('pending_escalation_count')) is not int or hold['pending_escalation_count'] < 0):
                        raise ValueError('invalid hold')
                    holds.append({k: hold[k] for k in ('canonical_username', 'control_state', 'pending_escalation_count')})
                try:  # v1 has not parsed the collector config yet; a bad one is the collector's failure
                    target = (collector if v2 else json.loads(paths['collector_config'].read_text(encoding='utf-8'))).get('target_id')
                except (OSError, ValueError, AttributeError):
                    target = None
                stage = 'browser'
                browser = _browser_lock(browser_lock)
                try:
                    if isinstance(target, str) and target:
                        heal = invoke([sys.executable, str(Path(__file__).with_name('browser_heal.py')), '--config', str(paths['collector_config'])], timeout=90)
                        if heal.get('status') != 'ok':
                            reason = heal.get('reason')
                            reason = reason if isinstance(reason, str) and reason in REASONS else 'unknown'
                            raise ValueError('browser blocked')
                    stage = 'collector'
                    try:
                        before = paths['observation'].stat()
                        stamp = (before.st_ino, before.st_mtime_ns, before.st_size)
                    except FileNotFoundError:
                        stamp = None
                    # ponytail: generous fixed cap (DM scroll + 7 comment pages at up to 40 s each); per-stage deadlines if ticks ever overlap.
                    collected = invoke([sys.executable, str(paths['collector_script']), '--config', str(paths['collector_config'])], timeout=600)
                    if collected.get('reason') == 'incomplete_known_dm_coverage':  # Reddit's DM list still hydrating: one retry
                        time.sleep(20)
                        collected = invoke([sys.executable, str(paths['collector_script']), '--config', str(paths['collector_config'])], timeout=600)
                    if collected.get('status') != 'ok':
                        reason = collected.get('reason')
                        reason = reason if isinstance(reason, str) and reason in REASONS else 'unknown'
                        raise ValueError('collector blocked')
                finally:
                    browser.close()
                after = paths['observation'].stat()
                if stamp == (after.st_ino, after.st_mtime_ns, after.st_size):
                    raise ValueError('observation not updated')
                obs = json.loads(paths['observation'].read_text(encoding='utf-8'))
                if v2 and (not isinstance(obs, dict) or type(obs.get('schema_version')) is not int or obs['schema_version'] != 2):
                    raise ValueError('invalid observation schema')
                epoch = str(int(time.time()) // (60 * minutes))
                if config.get('schema_version') == 2:
                    obs['full_scan_epoch'] = epoch
                if validate_observation(obs, account) is None:
                    raise ValueError('collector blocked')
                if v2:
                    buyers, _ = _database_users(database)
                    for row in obs['conversations']:
                        control = buyers[row['username'].lower()][1]
                        if control in ('needs_owner', 'human_owned', 'closed'):
                            row['control_state'] = control
                            row['automation_allowed'] = False
                    validate_observation(obs, account)
                try:
                    prior = load_state(paths['state'])
                except ValueError:
                    stage = 'gate'  # the gate would reject the same state
                    raise
                obs['full_scan_epoch'] = epoch
                save(paths['observation'], obs)
                stage = 'gate'
                items = _items(prior, obs)
                mark = _mark(pre['database']) if any(items.values()) else 0
                cmd = [sys.executable, str(paths['gate_script']), '--state', str(paths['state']), '--observation', str(paths['observation'])]
                if account is not None:
                    cmd += ['--expected-account', account]
                if bootstrap:
                    cmd.append('--bootstrap')
                if migrate:
                    cmd.append('--migrate')
                gate = invoke(cmd)
                if (gate.get('status') != 'OK' or type(gate.get('wakeAgent')) is not bool
                        or not isinstance(gate.get('reasons'), list)
                        or not all(isinstance(x, str) for x in gate['reasons'])
                        or (gate.get('pending_fingerprint') is not None and
                            (not isinstance(gate['pending_fingerprint'], str) or not HEX.fullmatch(gate['pending_fingerprint'])))
                        or gate['wakeAgent'] != (gate.get('pending_fingerprint') is not None)):
                    raise ValueError('gate invalid')
                out = {'status': 'TIXSELLER_CONTEXT_READY', 'wakeAgent': gate['wakeAgent'],
                       'pending_fingerprint': gate['pending_fingerprint'], 'reasons': gate['reasons'],
                       'observation': str(paths['observation']),
                       'scan_kind': 'hourly_full_scan_due' if (bootstrap or migrate or
                           (v2 and prior is not None and prior.get('full_scan_epoch') != epoch) or
                           'periodic_full_scan' in gate['reasons']) else 'incremental',
                       'database': pre['database'], 'actionable_holds': holds,
                       **{k: pre[k] for k in COUNTS}}
                token = gate['pending_fingerprint']
                if token is not None and token != (prior or {}).get('pending'):  # a newly issued token: bind it to this observation
                    bound = {kind: {key: mark for key in items[kind]} for kind in KINDS}
                    try:
                        carried = _read_manifest(manifest_path)
                    except (OSError, ValueError):
                        carried = None
                    if carried is not None and carried['token'] == prior['pending']:  # unfinished older items keep their own marks
                        bound = {kind: {**carried['items'][kind], **bound[kind]} for kind in KINDS}
                    body = {'version': 1, 'token': token, 'issued_at': datetime.now(timezone.utc).isoformat(), 'database': pre['database'],
                            'observation': obs, 'items': bound, 'unchecked_requests': 0 if v2 else obs['request_count']}
                    save(manifest_path, {**body, 'sha256': _digest(body)})
                    _sync_directory(manifest_path.parent)
                if v2:
                    out.update(schema_version=2, run_id=obs['run_id'], coverage={
                        source: {k: cover[k] for k in ('status', 'complete', 'context')}
                        for source, cover in obs['coverage'].items()})
    except Exception as exc:  # fail closed: an uncaught crash would make Hermes wake the model
        reason = 'browser_busy' if isinstance(exc, BrowserBusy) else reason
        out = {'status': 'TIXSELLER_CONTEXT_BLOCKED', 'wakeAgent': False, 'error_stage': stage, 'error_type': _error_type(exc),
               **({'error_reason': reason} if reason else {}),
               **({'incomplete': exc.incomplete} if isinstance(exc, AckIncomplete) else {})}
    out['checked_at'] = datetime.now(timezone.utc).isoformat()
    out['alert'] = 'disabled' if alerts is None else 'not_applicable'
    try:
        if health is None:
            return out, 1 if ack is not None else 0
        if any(health == p or (health.exists() and p.exists() and os.path.samefile(health, p)) for p in protected):
            raise ValueError('health path collides')
        save(health, out)
        if alerts is not None and ack is None:
            # Recheck all aliases after the poll, before any alert file is touched.
            for i, path in enumerate(all_paths):
                for other in all_paths[:i]:
                    if path.resolve() == other.resolve() or (path.exists() and other.exists() and os.path.samefile(path, other)):
                        raise ValueError('late path collision')
            if out.get('error_reason') == 'browser_busy':
                pass  # someone else is using the browser: quiet, no incident, no recovery re-arm
            elif out['status'] == 'TIXSELLER_CONTEXT_BLOCKED':
                out['alert'] = _blocker_alert(alerts, out)
                save(health, out)
            else:
                _blocker_alert(alerts, None)  # recovered: re-arm so a later outage alerts again
    except Exception as exc:  # same fail-closed rule after the poll
        out = {'status': 'TIXSELLER_CONTEXT_BLOCKED', 'wakeAgent': False, 'error_stage': 'health', 'error_type': _error_type(exc), 'checked_at': out['checked_at'], 'alert': out['alert'] if out['alert'] != 'not_applicable' else 'storageblocked'}
    return out, 1 if ack is not None and out['status'] != 'TIXSELLER_CONTEXT_READY' else 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, default=Path(__file__).resolve().parent / 'runtime/cheap-watcher-config.json')
    parser.add_argument('--ack')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--bootstrap', action='store_true')
    mode.add_argument('--migrate', action='store_true')
    mode.add_argument('--init-alerts', action='store_true')
    args = parser.parse_args()
    out, rc = check(args.config, args.ack, bootstrap=args.bootstrap, migrate=args.migrate, initialize_alerts=args.init_alerts)
    print(json.dumps(out, sort_keys=True, separators=(',', ':')))
    return rc


if __name__ == '__main__':
    raise SystemExit(main())
