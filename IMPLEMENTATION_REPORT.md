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

## Not executed / not deployed

**Real-journal import and idempotence smoke remain blocked.** The implementation worker's container required a separate `unsandboxed(...)` permission for its snapshot-import command. That permission was not granted. A request to use uv for environment management was not treated as permission to leave isolation. The denied import was not rerouted through another tool.

Accordingly there are **no verified real-buyer/source counts**, no verified per-buyer production queries, and no new production database asserted by this report. Synthetic fixtures are not production evidence. Input-preservation hashes were not independently rechecked after that boundary.

No live campaign files, Reddit conversations, cron instructions, Telegram messages, payments, reservations or transfers were changed by this build. The source is not wired into the live watcher; local passing tests do not establish inbox coverage or resolution of pending requests.

## Known limits and integration gate

- Legacy URLs remain verbatim untrusted evidence. New live-observation URLs are validated.
- Identity-less escalations conservatively retain old pending items when their mutable payload changes. Previously hash-keyed items are not automatically migrated. Authorized reconciliation is required.
- An invalidated escalation does not itself release `needs_owner`. Authorized parent action must reconcile pending escalation evidence and explicitly change control state. `control` alone does not resolve an active pending escalation.
- A manual seller message is not inferred from prose and does not automatically claim conversation ownership: the watcher/owner must explicitly set the appropriate hold. Additional observations of an existing event are retained as source evidence; the original event attribution is not silently overwritten.
- Historical imports do not become current live truth. `live_observed` is the authorized caller's assertion, not this offline store independently reading Reddit.
- This store does not enforce remote-send authorization. Integration must read context and control before drafting, inspect actual live author/direction and conversation, enforce human holds, verify exact outgoing sends, then record observations with native stable IDs.

Before rollout, obtain the missing scope approval, run the isolated real-journal smoke and unchanged-input check, review actual legacy incompatibilities, then wire the read-before-reply / record-after-verification contract into the separate watcher. Do not add Twenty or a second conversation authority to bypass these gates.
