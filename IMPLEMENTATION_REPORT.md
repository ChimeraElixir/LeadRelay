> Historical document: parts are out of date (it predates the live watcher). README.md describes the current system.

# Implementation verification

## Delivered

- `buyer_context.py`: standard-library SQLite CLI with `sync`, `show`, `list`, `record`, and `control`.
- `test_buyer_context.py`: isolated synthetic tests using real SQLite and CLI subprocesses.
- `README.md` and `BUYER_CONTEXT.md`: uv setup, exact commands, observation schema, privacy and integration boundaries.

One campaign and one configured seller. No web app, daemon, ORM, third-party Python package, or CRM installation. Twenty remains v2.

## Parent-verified execution

Environment: `uv 0.12.1`, CPython `3.12.13`; project `.venv/pyvenv.cfg` identifies uv and disables system site packages. The running interpreter was the project's `.venv/bin/python`, with `sys.prefix != sys.base_prefix`.

Commands:

```sh
.venv/bin/python -m unittest test_buyer_context.py -v
.venv/bin/python buyer_context.py --help
```

Independent parent execution returned **17 tests, OK**. Help returned exit 0 and listed all five subcommands.

Coverage includes same-account public/DM linkage; different-buyer isolation; multiple source threads; unchanged-import idempotence; provenance and conflicting historical facts; human-hold preservation; invalidated versus active escalation; stable-identity escalation status transitions; malformed-input rollback; invalid usernames; URL traversal across public/chat routes; explicit sender/direction contradictions; repeat-event source retention; unknown-message attribution; and structured nested records.

Parent observed a focused RED before the ambiguous-message fix:

```sh
.venv/bin/python -m unittest test_buyer_context.BuyerContextTestCase.test_import_does_not_guess_message_sender_or_seller_operator -v
```

It failed because unknown and other-account labels were attributed as buyer events. After the fix the full suite passed. A separate fix worker recorded RED/GREEN for five additional review regressions in an ignored local report; the parent independently verified the final complete suite rather than relying on the worker's success claim.

## Review corrections

- `unresolved` no longer matches a resolved-status substring and clears a pending escalation.
- Shared event writing checks imported message metadata for coherent sender/direction. Ambiguous or conflicting legacy attribution remains raw evidence, not an invented attributed event. Imported seller operator is unspecified rather than guessed from the seller label.
- Escalations use stable explicit identity when present, so status updates do not create a second pending item. Reopening a resolved escalation restores its pending status and hold; repeated import stays deduplicated. Historical evidence remains retained; sync never releases a control hold automatically.
- Generic structured nested username records are collected without narrative/NLP inference; direct nested identity conflicts fail closed.
- Public and chat URL validation rejects dot-segment traversal, encoded separators and backslashes before accepting supported route forms.

## Real-snapshot verification

The owner subsequently approved one session-only unsandboxed journal test. A dedicated agy invocation ran the reviewed private smoke harness using the existing uv environment, with no denied actions and exit 0. No global permissions were changed. The harness imported the existing read-only snapshot twice into a fresh ignored database, then exercised actual `list` and `show` commands.

Observed snapshot totals: **29 buyers, 61 source links, 73 source records, 29 events, 112 facts, and 3 pending items**. The second import added zero buyers/sources/records/events and all logical totals remained unchanged. `list` reported one actionable hold; a held buyer's view rejected automation, and another checked view retained both public and DM sources. Four records without structured usernames were excluded rather than guessed into identities.

Input hashes were unchanged across the check. The parent read back the exact SQLite artifact independently, verified the declared counts against both sync outputs, and passed SQLite integrity and foreign-key checks. Private output directory mode was 0700. All real buyer payloads and test artifacts remain under ignored runtime paths, outside Git.

These are **snapshot** results, not live inbox coverage or proof pending requests were handled. The owner separately approved connecting the store to the existing watcher; operational rollout is tracked separately below.

## Known limits and integration gate

- Legacy URLs remain verbatim untrusted evidence. New live-observation URLs are validated.
- Identity-less escalations conservatively retain old pending items when their mutable payload changes. Previously hash-keyed items are not automatically migrated. Authorized reconciliation is required.
- An invalidated escalation does not itself release `needs_owner`. Authorized parent action must reconcile pending escalation evidence and explicitly change control state. `control` alone does not resolve an active pending escalation.
- A manual seller message is not inferred from prose and does not automatically claim conversation ownership: the watcher/owner must explicitly set the appropriate hold. Additional observations of an existing event are retained as source evidence; the original event attribution is not silently overwritten.
- Historical imports do not become current live truth. `live_observed` is the authorized caller's assertion, not this offline store independently reading Reddit.
- This store does not enforce remote-send authorization. Integration must read context and control before drafting, inspect actual live author/direction and conversation, enforce human holds, verify exact outgoing sends, then record observations with native stable IDs.

Before rollout, verify the real-journal smoke and unchanged-input check, review actual legacy incompatibilities, then wire the read-before-reply / record-after-verification contract into the separate watcher. Do not add Twenty or a second conversation authority to bypass these gates.

## Watcher integration verification

The owner approved wiring the existing watcher without manually triggering it or sending test messages. The job was temporarily paused, and its original prompt/metadata and campaign operating files were backed up privately. The reviewed no-send `watcher_preflight.py` and `buyer_context.py` were deployed together inside the active profile's scripts directory, with an ignored private config pointing to the **current** campaign journal and a separate private live SQLite database. Production code bytes matched reviewed source.

The parent ran the deployed preflight and then Hermes' actual pre-run script executor using the saved job's script, workdir and uv-managed interpreter. Both returned `TIXSELLER_CONTEXT_READY`. The current-journal import contained **29 buyers, 61 source links, 79 source records, 29 events, 3 pending items, and one actionable hold**; this differs from the earlier snapshot's source-record count because the live journal progressed. The journal itself was unchanged by the import. The saved job's full prompt assembled successfully with the actual pre-run output and required hold/context rules, without starting an agent or browser.

The full suite now has **27 passing tests** covering buyer context and the no-send preflight. New coverage verifies idempotence, fresh config reads, manual-hold preservation, malformed/missing config/source handling, same-file/hardlink protection, invalid SQLite handling, deleted held databases, empty/uninitialized stores, runtime commands not recreating databases, and URI-special-character paths. Preflight errors return BLOCKED/nonzero without READY or raw error payloads.

Review also caught silent database recreation as a hold-loss risk. The shared SQLite boundary now uses existing-only URI `mode=rw` for runtime commands and preflight, validates initialized control tables, and never creates a replacement database after loss. Only explicitly owner-authorized manual sync retains initial bootstrap. Automatic journal replay cannot recover manual holds; missing state requires owner recovery.

The live operating instructions and exact persisted cron prompt now require a current-run READY result, per-buyer control checks before request acceptance/replies, verified observations for new identities, explicit durable human takeover, and observation recording after live verification. Existing model, 15-minute schedule, browser skills, continuity, delivery and workdir are preserved. These remain agent operational rules, not a hard remote-send proxy.

No manual cron run, browser interaction, Reddit send, Telegram test message, payment, reservation or transfer was used in this rollout. Completion of a future scheduled buyer-handling run remains separate from these no-send integration checks. Resume/readback and Git publication are verified separately by the parent.
