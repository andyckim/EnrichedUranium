"""Org-level subscription management (sales-led, 14-day trial)."""

import logging
from datetime import datetime, timezone, timedelta

from quopilot.storage.db import get_org_subscriptions

log = logging.getLogger("quopilot.subscription")

TRIAL_DAYS = 14


def get_org_subscription(org_id):
    """Return the subscription document for an org, or None."""
    return get_org_subscriptions().find_one({"org_id": org_id}, {"_id": 0})


def ensure_trial(org_id):
    """Create a 14-day trial subscription for an org if none exists. Idempotent."""
    coll = get_org_subscriptions()
    if coll.find_one({"org_id": org_id}):
        return
    now = datetime.now(timezone.utc)
    coll.insert_one({
        "org_id": org_id,
        "status": "trial",
        "trial_started_at": now,
        "expires_at": now + timedelta(days=TRIAL_DAYS),
        "activated_at": None,
        "plan": None,
    })
    log.info("Created trial subscription for org=%s (expires in %d days)", org_id, TRIAL_DAYS)


def is_active(subscription):
    """Return True if the subscription grants access."""
    if not subscription:
        return False
    status = subscription.get("status")
    if status == "active":
        return True
    if status == "trial":
        expires_at = subscription.get("expires_at")
        if expires_at:
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            return expires_at > datetime.now(timezone.utc)
    return False


def days_remaining(subscription):
    """Return whole days left in a trial, or None if not applicable."""
    if not subscription or subscription.get("status") != "trial":
        return None
    expires_at = subscription.get("expires_at")
    if not expires_at:
        return None
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return max(0, (expires_at - datetime.now(timezone.utc)).days)


def activate_org(org_id, plan="standard"):
    """Activate a full subscription for an org (sales-led provisioning)."""
    now = datetime.now(timezone.utc)
    get_org_subscriptions().update_one(
        {"org_id": org_id},
        {"$set": {
            "org_id": org_id,
            "status": "active",
            "expires_at": None,
            "activated_at": now,
            "plan": plan,
        }},
        upsert=True,
    )
    log.info("Activated subscription for org=%s (plan=%s)", org_id, plan)


def subscription_info(subscription):
    """Return a serializable dict describing the subscription state."""
    if not subscription:
        return {"status": "none", "days_remaining": None}
    status = subscription.get("status")
    if status == "trial" and not is_active(subscription):
        status = "expired"
    return {
        "status": status,
        "days_remaining": days_remaining(subscription) if status == "trial" else None,
    }
