"""
Keep the imported GTFS in step with the published one.

status.json carries ``static_feed_version``, so a check costs one tiny request;
the 21 MB zip is downloaded only when that version differs from the active feed.
Run nightly by ``sync_live_feed --loop`` or by hand: ``import_gtfs --if-changed``.
"""
from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache

from apps.buses.services import apsrtc_service, sync_service
from apps.buses.services.apsrtc_service import FeedError
from apps.transit.services import trip_context
from apps.transit.services.gtfs_import import GtfsImportError, download_gtfs, import_gtfs, read_feed_version
from common.utilities import utc_now

logger = logging.getLogger(__name__)

KEY_LAST_CHECK = "gtfs:last_check"
LOCK_SECONDS = 30 * 60
# A new feed with fewer than this share of the current routes/stops/trips is treated as broken.
MIN_KEEP_RATIO = 0.5
IST = ZoneInfo("Asia/Kolkata")


class UpdateStatus:
    UP_TO_DATE = "up_to_date"
    UPDATED = "updated"
    FAILED = "failed"  # old data stays in use; tried again on the next check
    SKIPPED = "skipped"  # another check is still running


@dataclass
class UpdateResult:
    status: str
    published_version: str | None = None
    message: str = ""


def last_check() -> dict:
    return cache.get(KEY_LAST_CHECK) or {}


def next_run_at(now: datetime) -> datetime:
    """The next GTFS_UPDATE_HOUR o'clock (India time) strictly after ``now``."""
    local = now.astimezone(IST)
    run = local.replace(hour=settings.GTFS_UPDATE_HOUR, minute=0, second=0, microsecond=0)
    return run if run > local else run + timedelta(days=1)


def fetch_published_version() -> str:
    payload = apsrtc_service.fetch_json(settings.APSRTC["STATUS_URL"]).payload
    version = payload.get("static_feed_version") if isinstance(payload, dict) else None
    if not version:
        raise GtfsImportError("status.json has no static_feed_version")
    return str(version).strip()[:64]


def update_if_changed() -> UpdateResult:
    with sync_service.sync_lock("gtfs_update", LOCK_SECONDS) as acquired:
        if not acquired:
            return UpdateResult(UpdateStatus.SKIPPED, message="another GTFS update is still running")
        result = UpdateResult(UpdateStatus.FAILED)
        try:
            _update(result)
        except (FeedError, GtfsImportError) as exc:
            result.message = str(exc)
        except Exception as exc:
            logger.exception("GTFS update crashed")
            result.message = f"{exc.__class__.__name__}: {exc}"
        cache.set(KEY_LAST_CHECK, {
            "checked_at": utc_now(),
            "status": result.status,
            # A failed request must not erase the version learnt earlier
            "published_version": result.published_version or last_check().get("published_version"),
            "message": result.message,
        }, timeout=None)
    log = logger.warning if result.status == UpdateStatus.FAILED else logger.info
    log("GTFS check: %s (published %s) %s", result.status, result.published_version, result.message)
    return result


def _update(result: UpdateResult) -> None:
    trip_context.reset_feed_memo()
    feed = trip_context.active_feed()
    current = feed.version if feed else None
    result.published_version = fetch_published_version()
    if current == result.published_version:
        result.status = UpdateStatus.UP_TO_DATE
        return

    url = settings.APSRTC["GTFS_URL"]
    with tempfile.TemporaryDirectory() as tmp:
        folder = download_gtfs(url, Path(tmp))
        downloaded = read_feed_version(folder)
        if downloaded != result.published_version:
            # The zip and status.json are published separately; don't import a half-finished release.
            raise GtfsImportError(
                f"downloaded GTFS is version {downloaded or '?'}, expected {result.published_version}"
            )
        stats = import_gtfs(folder, source_label=url, min_keep_ratio=MIN_KEEP_RATIO)
    trip_context.reset_feed_memo()
    result.status = UpdateStatus.UPDATED
    result.message = f"{current or 'none'} -> {downloaded}: {stats.routes} routes, {stats.stops} stops, {stats.trips} trips"
