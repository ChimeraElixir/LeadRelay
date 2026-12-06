# LeadRelay

LeadRelay keeps a campaign-scoped buyer context for a Reddit ticket campaign and decides when an agent needs to act. A local SQLite store holds one record per Reddit username (public sources, DM rooms, events, facts, pending items, control state) and imports a legacy JSON journal into it. A no-LLM watcher reads the seller's logged-in desktop Chrome through the `agent-browser` CLI, records what it saw, and wakes an agent run only when something needs handling. This code does not send Reddit messages or accept requests; that remains agent work under prompt policy.

Python 3.12, standard library only, no server.

Store details, observation format and CLI examples: [BUYER_CONTEXT.md](BUYER_CONTEXT.md).

## Components

- `buyer_context.py` — SQLite store and CLI (`sync`, `show`, `list`, `record`, `control`).
- `watcher_preflight.py` — refreshes the store from the journal before each tick; prints READY/BLOCKED.
- `cheap_watcher.py` — the tick: locks, preflight, browser heal, collector, gate, manifest, alerts, `--ack`.
- `browser_heal.py` — re-attaches `agent-browser` to desktop Chrome and restores the dedicated tab.
- `inbox_collect.py` — read-only collector: account proof, request list, DM previews, optional comment watch.
- `inbox_gate.py` — durable wake gate; issues and clears exact-match pending tokens.

## How a tick works

1. Take the poll lock (`<state>.poll.lock`, blocking) so ticks never overlap.
2. Run preflight: sync the journal into the store and read actionable holds. Anything other than READY stops the tick.
3. Take the browser lock (`browser.lock` beside the state file) without waiting. If it is held, the tick reports `browser_busy` and stays quiet.
4. Run `browser_heal.py` (when a collector target is configured): re-attach to Chrome and make sure the dedicated tab is on the requests page.
5. Run `inbox_collect.py`: verify the account, read the request list, scroll the DM list to the end, read previews for known buyers only, and (if configured) check comments on the listings in the campaign file. It writes an observation file atomically, and that file must change.
6. Release the browser lock. Browser work ends before the gate runs.
7. Run `inbox_gate.py` against saved state. If something wake-worthy changed, it saves a new random pending token.
8. Write a manifest that binds the token to the items it covers and to the store's high-water mark.
9. Print one JSON object (`status`, `wakeAgent`, `pending_fingerprint`, `reasons`, counts, holds), write the health file, and on BLOCKED send one blocker alert if alerts are configured.

## What wakes the model

Only `wakeAgent: true` wakes the model. The gate sets it only while a pending token exists.

Wakes:
- The first observation.
- A change in the signature of a conversation the bot may automate. The signature covers room, last-message preview, time and badges, so a reply sent from the seller account changes it too.
- A change in the request list.
- A new comment id on a campaign listing, from an author other than the seller account or AutoModerator.
- The hourly full-scan epoch (`full_scan_minutes`, default 60), even when no item changed.
- Every tick while a token is still pending and unacknowledged: the same token is returned and wakes again.

Does not wake:
- Unchanged observations.
- Conversations under a hold are not answered, but a change in their preview can still trigger one model run (which then does nothing for them).
- Holds as such. `holds_present` in `reasons` is informational.
- A conversation that disappears from the DM list. Absence is not evidence, and state is kept.
- Journal sync and preflight.
- BLOCKED ticks and `browser_busy`. BLOCKED goes to the health file and the alert path.
- Comments by the seller account or AutoModerator.

## Fail-closed rules

- An uncaught exception in a tick is reported as BLOCKED with `wakeAgent: false` and exit 0. A crash would otherwise let Hermes wake the model.
- Config paths must be absolute, must not collide (including hard links), and must parse. Invalid config is BLOCKED before any observation is written.
- Preflight must return READY with integer counts; any other output is BLOCKED.
- Browser heal must return `ok`; anything else is BLOCKED.
- The collector must return `ok`, and the observation file must change (inode, mtime or size). Otherwise BLOCKED.
- Observations must validate. A blocked observation makes the gate return BLOCKED.
- Gate output must be well-formed, and `wakeAgent` must equal "a pending token is present".
- The collector verifies the account profile proof before reading. It navigates only to an allow-list of Reddit URLs (home page, chat, requests and campaign listings), and re-checks the tab and URL before each click or evaluation.
- A missing or uninitialized database blocks preflight. Nothing rebuilds it from the journal.
- A tick that fails before the gate runs never clears a pending token or changes gate state. A failure after the gate has saved is reported as BLOCKED, but the saved state stands.

## Holds

- Control states: `bot_active` and `awaiting_buyer` allow automation. `needs_owner`, `human_owned` and `closed` are holds.
- Set a hold with `buyer_context.py --db <db> control <username> --state <state> --reason <text>`. This records `manual_control`.
- Sync never overwrites a manual control and never clears a hold. Sync can set `needs_owner` from a pending owner escalation, but only for buyers with no hold and no manual control.
- Held conversations get `automation_allowed: false`. The model never writes to them, and the ACK counts them as already dispositioned.
- Release is `control --state bot_active` or `awaiting_buyer`. The code does not check who runs it; the store's policy is that only the owner releases.
- Holds live only in the database. If it is lost, holds are lost too; recovery is an owner action, not a journal replay.

## Checked ACK

After the agent has journaled a disposition for every item bound to the pending token:

```sh
.venv/bin/python cheap_watcher.py --config <cfg> --ack <pending_fingerprint>
```

- Allowed dispositions: `handled`, `verified_replied`, `verified_accepted_awaiting_reply`, `awaiting_buyer`, `excluded_with_evidence`, `suppressed_owner_hold`, `blocked`, `needs_owner`.
- `unknown_send` never completes an item and is reported as incomplete.
- A disposition counts only if it was stored after the token was issued. It is read from the journal entry's or the `record` fact's `disposition` field.
- Conversations match by username. Comments and requests match by native id (`target_id`, `target`, `thingid`, `comment_id`, `request_event_id`).
- Incomplete: exit 1, BLOCKED with the missing usernames or ids, gate untouched, token still pending.
- On v1 observations, requests are not itemized. The ACK reports `unchecked_requests` when that count is non-zero.
- Tokens issued before manifests existed ACK as `legacy_unchecked` with no disposition check.
- The ACK does not take the browser lock. It clears only the exact current token.

## Setup

1. Create the environment: `uv venv --python 3.12 .venv`. No packages to install.
2. Install the `agent-browser` CLI so `agent-browser` is on the PATH of the user that runs the watcher.
3. Start desktop Chrome with remote debugging on port 9222 and sign in to the seller account. `browser_heal.py` reads `DevToolsActivePort` from `~/.config/google-chrome/` and requires port 9222 on its first line. It never launches a headless browser.
4. Create private config under `runtime/` (gitignored, with `*.sqlite3`, `.env` and `*.log`). Keep these files owner-only and out of Git. Key names only:
   - Preflight config (default `runtime/watcher-config.json`): absolute `journal` and `db` paths.
   - Watcher config (default `runtime/cheap-watcher-config.json`): absolute `preflight_script`, `collector_script`, `collector_config`, `gate_script`, `observation`, `state` and `health` paths. Optional `full_scan_minutes` and `alerts` (`target`, `state`, `report`).
   - Collector config: `session`, `target_id`, `expected_account`, `database`, `output`, and optional `campaign` (the listing file for comment watch). `browser_heal.py` rewrites `target_id`.
5. Bootstrap the store once with an owner-authorized `buyer_context.py --db <db> sync --journal <journal>`. The CLI help calls bootstrap owner-only; the code only creates the database on `sync`.
6. If alerts are configured, run `cheap_watcher.py --init-alerts` once. It creates the alert state file exclusively.
7. Run a tick: `.venv/bin/python cheap_watcher.py --config runtime/cheap-watcher-config.json`. This reads the live inbox and writes the store, observation, state and health files. Run it only when you intend a live read.
8. Wrap manual browser work in `flock <state-dir>/browser.lock <cmd>` so it does not collide with a tick.
9. Schedule the watcher as the pre-run script of the agent job. The job runs only when `wakeAgent` is true. The job prompt and model settings are private.

## Running tests

```sh
.venv/bin/python -m unittest discover
```

Tests use fake runners and temporary files. They do not need Chrome or Reddit. Some are skipped unless `node` or `HERMES_NATIVE_ROOT` is available.

## Not implemented yet

- Checked send/accept wrapper (Task 6). No code sends or accepts; the ACK checks dispositions only.
- Notifications surface (Task 4). The only notification is the blocker alert described above.
- Per-source degradation. Any blocked or incomplete source blocks the whole observation; the watcher never runs on partial coverage.
- A v2 collector. `inbox_gate.py` and `cheap_watcher.py` accept `schema_version: 2` (per-source coverage, source items, pending targets), but `inbox_collect.py` emits only the v1 shape. This repo has no v2 collector.
- Twenty CRM integration (deferred to v2).

## Limits

- Comment watch reads only the listing URLs in the campaign file, each checked against a listing-URL pattern. It does not search or browse other threads.
- Owner-reply wake costs one extra model run: a reply from the seller account in an automation-allowed DM changes that conversation's signature.
- Sends are governed by agent prompt policy, not by this code. The only outbound message this code sends is a blocker alert.
- Reddit markup and `agent-browser` output are external. Attribute names live in `inbox_collect.py`; a markup change produces blocked ticks, not repairs.
- The v1 collector and gate hard-code one seller account name.
- The browser lock coordinates only with tools that take it. Other browser activity can still disturb the tab.
- A failed alert send is recorded as `unknown` and not retried, so that incident does not alert again.
- Single host, local SQLite.
