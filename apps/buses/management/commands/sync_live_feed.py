"""
Run feed synchronization without Celery.

    python manage.py sync_live_feed            # one pass of all three feeds
    python manage.py sync_live_feed --loop     # keep syncing every BUS_SYNC_INTERVAL seconds

The loop also starts the nightly GTFS check (GTFS_AUTO_UPDATE, GTFS_UPDATE_HOUR) in a
separate process, so bus updates continue while a new feed is downloaded and imported.
Celery Beat can schedule the three sync functions instead; don't run both.
"""
import logging
import subprocess
import sys
import time

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from apps.buses.services import sync_service
from apps.transit.services import gtfs_update
from common.utilities import utc_now

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Synchronize APSRTC vehicle positions, trip updates and feed status."

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true", help="Run continuously.")
        parser.add_argument(
            "--only", choices=["vehicles", "trips", "status"], help="Sync a single feed only."
        )

    def handle(self, *args, loop=False, only=None, **options):
        interval = settings.BUS_SYNC_INTERVAL
        last_run = {"trips": 0.0, "status": 0.0}
        self._gtfs_process = None
        self._gtfs_next_run = gtfs_update.next_run_at(utc_now())
        try:
            while True:
                started = time.monotonic()
                self._run_once(only, last_run, force=not loop)
                if not loop:
                    return
                if only is None and settings.GTFS_AUTO_UPDATE:
                    self._maybe_update_gtfs(utc_now())
                time.sleep(max(1.0, interval - (time.monotonic() - started)))
        except KeyboardInterrupt:
            self.stdout.write("stopped")

    def _maybe_update_gtfs(self, now):
        if self._gtfs_process is not None and self._gtfs_process.poll() is not None:
            self._gtfs_process = None  # finished; poll() also reaps it
        if now < self._gtfs_next_run:
            return
        self._gtfs_next_run = gtfs_update.next_run_at(now)
        if self._gtfs_process is not None:
            return
        self.stdout.write("gtfs: checking for a new version")
        try:
            self._gtfs_process = subprocess.Popen(
                [sys.executable, str(settings.BASE_DIR / "manage.py"), "import_gtfs", "--if-changed"],
                cwd=str(settings.BASE_DIR),
            )
        except OSError:
            logger.exception("could not start the GTFS check")

    def _run_once(self, only, last_run, force):
        now = time.monotonic()
        jobs = []
        if only in (None, "vehicles"):
            jobs.append(("vehicle_positions", sync_service.sync_vehicle_positions))
        if only in (None, "trips") and (force or now - last_run["trips"] >= settings.TRIP_UPDATES_SYNC_INTERVAL):
            jobs.append(("trip_updates", sync_service.sync_trip_updates))
            last_run["trips"] = now
        if only in (None, "status") and (force or now - last_run["status"] >= settings.FEED_STATUS_CHECK_INTERVAL):
            jobs.append(("status", sync_service.check_feed_status))
            last_run["status"] = now

        for name, job in jobs:
            try:
                outcome = job()
            except Exception:
                if force:
                    raise
                # e.g. a briefly locked or restarted database: the loop must outlive it
                logger.exception("%s sync crashed; retrying on the next pass", name)
                close_old_connections()
                continue
            style = self.style.SUCCESS if outcome.status in ("success", "not_modified") else self.style.WARNING
            self.stdout.write(style(f"{name}: {outcome.status} count={outcome.total_vehicles} {outcome.message}"))
