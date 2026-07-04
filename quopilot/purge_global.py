"""Operational: purge the orphaned `_global`-namespaced cache entries.

The `_global` namespace held pre-multitenant seed data that active orgs must NOT
fall back to (the confirmed false-negative root cause). Once every active org has
been re-seeded under its own identity (`python -m quopilot.reseed --apply`), this
clears ONLY the stale `_global` entries so nothing can read them again.

Scoped and dry-run-by-default: it deletes just the `_global:` keys (Redis) / the
`_global` namespace dicts (memory), NEVER a blanket flush, and refuses to delete
anything without an explicit --apply.

    python -m quopilot.purge_global            # dry run: report what WOULD be deleted
    python -m quopilot.purge_global --apply    # delete only the _global entries

The `_global` NAMESPACE itself (and the single-org service-JWT seed path) is
retired in PR3; this command only clears its stale data.
"""

import argparse
import logging

from quopilot import config
from quopilot.storage import cache

log = logging.getLogger("quopilot.purge_global")


def main(argv=None):
    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    parser = argparse.ArgumentParser(
        description="Purge ONLY the orphaned _global-namespaced cache entries (dry-run by default).")
    parser.add_argument("--apply", action="store_true",
                        help="Actually delete. Without it, dry-run: report the _global keys and delete nothing.")
    args = parser.parse_args(argv)

    summary = cache.purge_global_namespace(apply=args.apply)
    keys = summary.get("keys", [])
    if args.apply:
        log.info("Purged _global namespace [backend=%s]: deleted %d entr(y/ies)%s",
                 summary["backend"], summary["deleted"],
                 f" ({summary['note']})" if summary.get("note") else "")
    else:
        log.info("[dry-run] would purge %d _global entr(y/ies) [backend=%s]%s",
                 len(keys), summary["backend"],
                 f" ({summary['note']})" if summary.get("note") else "")
        for k in keys:
            log.info("[dry-run]   %s", k)
        log.info("[dry-run] nothing deleted — re-run with --apply to delete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
