"""Operational: re-seed each active org's cache namespace from Salesforce.

Sweeps `org_credentials` and syncs `config.SYNC_OBJECT_TYPES` (validation rules
+ field metadata) for each org under that org's OWN identity, so every active
org's namespace is warm — the confirmed false-negative root cause the FN-fix
series closes (the shared `_global` namespace it once fell back to is retired).

Dry-run by default (lists the orgs it WOULD sync, hits nothing); pass --apply to
actually run the syncs. One org's failure is logged and the sweep continues to
the rest.

    python -m quopilot.reseed              # dry run: list target orgs
    python -m quopilot.reseed --apply      # actually sync each org's namespace

This is an operational convergence tool run by hand (or by firstmate/the
captain); the actual run against prod is a separate, deliberate step.
"""

import argparse
import logging

from quopilot import config
from quopilot.rules.validation import sync_field_metadata, sync_validation_rules
from quopilot.salesforce.oauth import list_org_ids

log = logging.getLogger("quopilot.reseed")


def reseed_all(apply=False, object_types=None):
    """Re-seed every active org's cache namespace. Returns {org_id: status}.

    status is "dry-run", "ok", or "failed: <reason>". A single org's failure is
    caught and recorded so the sweep never aborts partway through.
    """
    object_types = object_types or config.SYNC_OBJECT_TYPES
    org_ids = list_org_ids()
    log.info("Re-seed sweep: %d org(s), objects=%s, apply=%s",
             len(org_ids), object_types, apply)

    results = {}
    for org_id in org_ids:
        if not apply:
            log.info("[dry-run] would re-seed org=%s objects=%s", org_id, object_types)
            results[org_id] = "dry-run"
            continue
        try:
            for obj in object_types:
                n_rules = sync_validation_rules(obj, org_id=org_id)
                n_fields = sync_field_metadata(obj, org_id=org_id)
                log.info("Re-seeded org=%s obj=%s: %d rule(s), %d field(s)",
                         org_id, obj, n_rules, n_fields)
            results[org_id] = "ok"
        except Exception as e:  # noqa: BLE001 - one org's failure must not abort the sweep
            log.error("Re-seed FAILED for org=%s: %s", org_id, e)
            results[org_id] = f"failed: {e}"
    return results


def main(argv=None):
    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    parser = argparse.ArgumentParser(description="Re-seed each active org's cache namespace from Salesforce.")
    parser.add_argument("--apply", action="store_true",
                        help="Actually run the syncs. Without it, dry-run: list target orgs and hit nothing.")
    args = parser.parse_args(argv)

    results = reseed_all(apply=args.apply)
    ok = sum(1 for v in results.values() if v in ("ok", "dry-run"))
    failed = [org for org, v in results.items() if v.startswith("failed")]
    log.info("Re-seed sweep done: %d/%d succeeded%s",
             ok, len(results), f", failed={failed}" if failed else "")
    # Non-zero exit if any org failed under --apply, so an operator/CI notices.
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
