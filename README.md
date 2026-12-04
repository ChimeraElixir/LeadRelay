# tixSeller

Campaign-scoped Reddit ticket buyer context and human handoff tracking.

## V1 scope

- One identity record per verified Reddit username.
- Link public posts/comments, sent replies and DM rooms with source provenance.
- Keep historical observations distinct from live-verified facts.
- Track pending work, manual intervention and human-owned conversation holds.
- Use Python's standard library and SQLite; no CRM server or web app.

Twenty CRM integration is deferred to v2. Chatwoot is not installed.

## Privacy and operational boundary

This repository contains source, isolated synthetic tests and documentation only.
Keep real buyer messages, journals, databases, recordings, credentials and provider
configuration outside Git. A private repository is not a substitute for this rule.

The live Reddit watcher remains separate until this code has been built, tested
and reviewed. This repository currently contains the initial workspace only;
implementation is pending the coding worker's scoped command permission.
