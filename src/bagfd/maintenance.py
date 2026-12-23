"""When the game's own announcement says its servers are under maintenance.

A failed download alone can't tell maintenance from a block or a moved address:
during maintenance the Japan CDN answers 403 for every path, real or not. The
game publishes the window in a small JSON file that stays reachable, so ask
there after a failure. Everything specific to the current Japan operator's
files is in this module.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import requests

logger = logging.getLogger(__name__)

_JAPAN_TIME = timezone(timedelta(hours=9), "JST")
_TIMEOUT = 10
# Maintenance can end early or be extended: look again at least this often.
MAX_DEFER = timedelta(hours=1)


def japan_maintenance_end(
    session: requests.Session, *, server_info=None, server_info_url: str | None = None,
) -> datetime | None:
    """End (UTC) of the Japan maintenance that is on right now, or None.

    None also covers every case where that can't be confirmed (nothing
    announced, file unreachable or changed); this never raises.

    Args:
        session: Requests session.
        server_info: The parsed Japan server-info JSON, if already at hand.
        server_info_url: Where to get it otherwise.
    """
    try:
        if server_info is None:
            if not server_info_url:
                return None
            server_info = _get_json(session, server_info_url)
        notice_url = server_info["ConnectionGroups"][0]["ManagementDataUrl"]
        window = _get_json(session, notice_url)["Maintenance"]
        start, end = _japan_time(window["StartDate"]), _japan_time(window["EndDate"])
    except Exception as exc:
        logger.debug("Could not read the Japan maintenance announcement: %s", exc)
        return None
    return end if start <= datetime.now(timezone.utc) < end else None


def defer_after_failure(maintenance_end: datetime | None, default: timedelta) -> timedelta:
    """How long to wait before the next catalog check after a failed one."""
    if maintenance_end is None:
        return default
    return min(maintenance_end - datetime.now(timezone.utc), MAX_DEFER)


def _get_json(session: requests.Session, url: str):
    response = session.get(url, timeout=_TIMEOUT)
    response.raise_for_status()
    return response.json()


def _japan_time(value: str) -> datetime:
    """In UTC. The file gives Japan time without saying so."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_JAPAN_TIME)
    return parsed.astimezone(timezone.utc)
