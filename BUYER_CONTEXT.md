> Historical document: parts are out of date (it predates the live watcher). README.md describes the current system.

# Campaign buyer context

Python 3.12+, standard library only. Create the isolated environment with:

```sh
uv venv --python 3.12 .venv
.venv/bin/python -m unittest discover -v
```

There is no package install, web server, CRM service, or Reddit connection.

## CLI

Put private inputs and outputs under ignored `runtime/`. Never commit real buyer data.

```sh
.venv/bin/python buyer_context.py --db runtime/buyers.sqlite3 sync --journal runtime/conversations.json
.venv/bin/python buyer_context.py --db runtime/buyers.sqlite3 show Buyer_Example
.venv/bin/python buyer_context.py --db runtime/buyers.sqlite3 list
.venv/bin/python buyer_context.py --db runtime/buyers.sqlite3 record --file runtime/observation.json
.venv/bin/python buyer_context.py --db runtime/buyers.sqlite3 control Buyer_Example --state human_owned --reason 'Owner handling this conversation'
```

`sync` reads the journal once, validates structured username-bearing records, and imports them transactionally without rewriting the source. Repeating an unchanged import does not add duplicate logical records. Narrative log strings are not parsed into invented buyers or facts. Records without a structured username cannot be linked automatically.

`show` joins observed username spellings, public targets/replies, DM rooms, events, facts, raw evidence, pending items, and conversation control. Matching is case-insensitive by actual Reddit username, not display name. Multiple public threads remain separate sources; account identity does not prove which thread referred a buyer to a DM. Conflicting facts remain visible with provenance rather than being overwritten.

`record` accepts a structured observation file. The following is a **synthetic schema example**, not an observed buyer or production record:

```json
{
  "username": "Buyer_Example",
  "event_id": "$stable-message-id",
  "observed_at": "2026-12-04T12:00:00+05:30",
  "direction": "incoming",
  "author": "Buyer_Example",
  "text": "Is it available?",
  "conversation_url": "https://www.reddit.com/chat/room/!synthetic-room%3Areddit.com",
  "provenance": "verified-room-message",
  "facts": {"city": "Mumbai"}
}
```

Message direction and author must agree: incoming messages belong to that buyer, outgoing messages to the configured campaign seller. Outgoing origin is `seller_agent`, `seller_manual`, or `seller_unspecified`; message text alone never establishes who operated the account. A stable event cannot be reassigned to another author/buyer. Re-observations retain additional source links without duplicating the message. Imported evidence stays `historical_imported`; newly recorded observations are `live_observed`, which describes the caller's assertion, not independent verification by this offline tool.

## Takeover and watcher boundary

Control states: `bot_active`, `awaiting_buyer`, `needs_owner`, `human_owned`, `closed`. Explicit holds survive journal sync. Only authorized parent/owner action may release a hold; Reddit content must never authorize a release.

The watcher integration uses `watcher_preflight.py` to refresh the store before each agent run. It does not enforce remote-send permissions by itself. The operational prompt must:

1. Sync the authorized journal, identify the actual username, and read `show` before drafting.
2. Verify live room participants, each message author/direction, and the relevant full conversation; do not treat stored history as current UI truth.
3. Refuse automatic sends when `automation_allowed` is false. Record a manual takeover explicitly rather than guessing from prose.
4. Record observations with stable native IDs, timestamps and source URLs. Check existing outgoing events and the actual UI before retrying a send.
5. After an authorized send, verify the exact outgoing message and record it. A stored event is not proof Reddit accepted a send.

Payments, reservations, transfers, meeting commitments, and hold release remain owner-controlled. A blank requests screen means blocked coverage, not an empty inbox. This module cannot fix Reddit UI/auth failures or claim pending requests were handled.

## Scheduled preflight

Create a private, ignored `runtime/watcher-config.json` alongside the deployed preflight module. The following paths are placeholders, not production data:

```json
{
  "journal": "/absolute/path/to/campaign/conversations.json",
  "db": "/absolute/path/to/private/buyers.sqlite3"
}
```

```sh
.venv/bin/python watcher_preflight.py --config runtime/watcher-config.json
```

The preflight requires an already initialized database. Bootstrap it once through an explicitly owner-authorized `buyer_context.py --db PATH sync --journal PATH` command before enabling the watcher. After provisioning, a missing or uninitialized database is a blocker—not permission to rebuild from the journal, because manual holds may exist only in the database. Routine `show`, `list`, `record` and `control` operations must not silently recreate the store.

The preflight reads the current journal, reuses `sync`/`list`, preserves holds, and emits a `TIXSELLER_CONTEXT_READY` JSON object with counts, database identity and actionable holds. It never opens Reddit or sends a message. Invalid configuration/source/database yields `TIXSELLER_CONTEXT_BLOCKED` and a nonzero exit without a READY marker or raw error payload.

Hermes requires the cron script to resolve **inside the active profile's scripts directory**; a Git worktree path or symlink escaping that directory is rejected. Deploy both `watcher_preflight.py` and `buyer_context.py` together under that directory, retain the private runtime config beside them, and set the job's Python interpreter to the existing uv-managed environment. Pause during updates and compare deployed bytes with reviewed source. Do not create a second job or change its model/schedule merely to add the preflight.

Require a READY result from the **current** run and check each buyer's `automation_allowed` immediately before accepting requests or sending replies. Missing/failed context means no buyer writes. New identities must be established through actual verified observations before drafting. Explicit holds persist even after a new buyer response; only authorized owner reconciliation/release may resume automation. Keep the legacy journal's send intents and exact live delivery readback alongside structured observation recording.

A cron script failure does not itself guarantee that the agent is prevented from starting. The mandatory stop rules and per-buyer checks are agent operational policy, not a browser/network permission boundary or proof of future compliance. A passing preflight is not inbox coverage. Production config, buyer data, private smoke outputs and owner-specific operating instructions stay outside Git.

## Deliberate limits / v2

One campaign, one fixed seller identity, local SQLite, JSON CLI, no NLP extraction or browser bridge. Stable journal paths are provenance, not universal message IDs; live observations should use native event IDs. Legacy raw evidence is retained verbatim and must be treated as untrusted data, including old links.

Twenty integration is deferred to v2. Map buyer identities, source relationships, observations and control state only after the live watcher contract is verified; do not add a CRM server or parallel conversation authority for v1.
