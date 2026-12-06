"""Refresh an existing buyer context; never bootstrap or send messages."""

import argparse
import json
import os
from pathlib import Path


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path(__file__).resolve().parent / "runtime/watcher-config.json")
    args = parser.parse_args()
    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("configuration must be an object")
        paths = []
        for key in ("db", "journal"):
            value = config.get(key)
            if not isinstance(value, str) or not value.strip() or not Path(value).is_absolute() or "\x00" in value:
                raise ValueError("invalid configuration path")
            paths.append(Path(value))
        db, journal = paths
        if db.resolve() == journal.resolve() or (db.exists() and journal.exists() and os.path.samefile(db, journal)):
            raise ValueError("database and journal must be different files")
        from buyer_context import cmd_list, cmd_sync

        sync = cmd_sync(db, journal, allow_create=False)
        holds = cmd_list(db)["actionable_holds"]
        keys = ("buyers_total", "sources_total", "records_total", "events_total", "pending_items_total", "skipped_without_username")
        result = {"status": "TIXSELLER_CONTEXT_READY", "database": str(db), **{key: sync[key] for key in keys}, "actionable_holds": holds}
    except Exception as exc:
        print(json.dumps({"status": "TIXSELLER_CONTEXT_BLOCKED", "reason": f"{type(exc).__name__}: preflight could not load configuration or context"}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
