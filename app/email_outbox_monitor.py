"""Run independently of the email worker from the existing scheduler."""

import logging

import httpx
from postgrest.exceptions import APIError

from app.config import get_settings
from app.supabase_client import admin_database

logger = logging.getLogger(__name__)


def alert_reasons(health: dict) -> list[str]:
    reasons = []
    if (health["oldest_due_seconds"] or 0) > 300:
        reasons.append("backlog_stale")
    for field in ("unacknowledged_failed", "unacknowledged_review"):
        if health[field]:
            reasons.append(field)
    return reasons


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    try:
        health = admin_database(get_settings()).rpc("email_outbox_health", {}).execute().data
    except (APIError, httpx.RequestError) as exc:
        logger.error("email_outbox_alert reason=health_query_failed error_class=%s", type(exc).__name__)
        return 1
    logger.info("email_outbox_health %s", health)
    reasons = alert_reasons(health)
    for reason in reasons:
        logger.error("email_outbox_alert reason=%s", reason)
    return int(bool(reasons))


if __name__ == "__main__":
    raise SystemExit(main())
