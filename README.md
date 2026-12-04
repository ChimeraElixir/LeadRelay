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

## Run locally

```sh
uv venv --python 3.12 .venv
.venv/bin/python -m unittest test_buyer_context.py -v
.venv/bin/python buyer_context.py --help
```

See [BUYER_CONTEXT.md](BUYER_CONTEXT.md) for the CLI, observation format, takeover
rules and watcher integration boundary. The live Reddit watcher remains separate;
passing local tests does not mean pending Reddit requests have been handled.
