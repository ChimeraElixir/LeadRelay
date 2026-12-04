# Campaign buyer context

Python 3.12+, standard library only. Create the isolated environment with:

```sh
uv venv --python 3.12 .venv
.venv/bin/python -m unittest test_buyer_context.py -v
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

This store is **not yet wired into the live watcher** and does not enforce remote-send permissions by itself. Integration must:

1. Sync the authorized journal, identify the actual username, and read `show` before drafting.
2. Verify live room participants, each message author/direction, and the relevant full conversation; do not treat stored history as current UI truth.
3. Refuse automatic sends when `automation_allowed` is false. Record a manual takeover explicitly rather than guessing from prose.
4. Record observations with stable native IDs, timestamps and source URLs. Check existing outgoing events and the actual UI before retrying a send.
5. After an authorized send, verify the exact outgoing message and record it. A stored event is not proof Reddit accepted a send.

Payments, reservations, transfers, meeting commitments, and hold release remain owner-controlled. A blank requests screen means blocked coverage, not an empty inbox. This module cannot fix Reddit UI/auth failures or claim pending requests were handled.

## Deliberate limits / v2

One campaign, one fixed seller identity, local SQLite, JSON CLI, no NLP extraction or browser bridge. Stable journal paths are provenance, not universal message IDs; live observations should use native event IDs. Legacy raw evidence is retained verbatim and must be treated as untrusted data, including old links.

Twenty integration is deferred to v2. Map buyer identities, source relationships, observations and control state only after the live watcher contract is verified; do not add a CRM server or parallel conversation authority for v1.
