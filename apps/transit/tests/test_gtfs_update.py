import shutil
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import override_settings
from django.urls import reverse

from apps.buses.management.commands import sync_live_feed
from apps.buses.services import sync_service
from apps.buses.tests.factories import FakeResponse, FeedTestCase, patch_http
from apps.transit.models import GtfsFeed, Trip
from apps.transit.services import gtfs_update
from apps.transit.services.gtfs_import import import_gtfs
from apps.transit.services.gtfs_update import UpdateStatus, next_run_at
from apps.transit.tests.fixtures import GtfsFolder


def set_version(folder, version):
    path = Path(folder) / "feed_info.txt"
    path.write_text(path.read_text(encoding="utf-8").replace("test-1", version), encoding="utf-8")


class GtfsUpdateTests(FeedTestCase):
    """The imported feed is version test-1."""

    def setUp(self):
        super().setUp()
        with GtfsFolder() as folder:
            import_gtfs(folder)

    def run_update(self, published, zip_version=None, edit=None):
        def fake_download(url, destination):
            with GtfsFolder() as folder:
                set_version(folder, zip_version or published)
                if edit:
                    edit(folder)
                shutil.copytree(folder, destination, dirs_exist_ok=True)
            return destination

        payload = {"static_feed_version": published} if published else {}
        patcher, _ = patch_http({"status.json": FakeResponse(200, payload)})
        with patcher, mock.patch.object(gtfs_update, "download_gtfs", side_effect=fake_download) as download:
            return gtfs_update.update_if_changed(), download

    def active_version(self):
        return GtfsFeed.objects.get(is_active=True).version

    def test_same_version_downloads_nothing(self):
        result, download = self.run_update("test-1")
        self.assertEqual(result.status, UpdateStatus.UP_TO_DATE)
        download.assert_not_called()

    def test_new_version_is_imported_and_reported(self):
        result, _ = self.run_update("test-2")
        self.assertEqual(result.status, UpdateStatus.UPDATED, result.message)
        self.assertEqual(self.active_version(), "test-2")
        gtfs = self.client.get(reverse("buses:feed-status")).json()["gtfs"]
        self.assertEqual((gtfs["version"], gtfs["published_version"], gtfs["is_latest"]), ("test-2", "test-2", True))
        self.assertEqual(gtfs["last_check_status"], "updated")
        self.assertTrue(gtfs["last_checked_at"].endswith("Z"))

    def test_incomplete_feed_is_rejected_and_old_data_kept(self):
        def drop_most_trips(folder):
            path = folder / "trips.txt"
            path.write_text("\n".join(path.read_text(encoding="utf-8").splitlines()[:2]), encoding="utf-8")

        result, _ = self.run_update("test-2", edit=drop_most_trips)
        self.assertEqual(result.status, UpdateStatus.FAILED)
        self.assertIn("incomplete", result.message)
        self.assertEqual(self.active_version(), "test-1")
        self.assertEqual(Trip.objects.count(), 4)
        gtfs = self.client.get(reverse("buses:feed-status")).json()["gtfs"]
        self.assertEqual((gtfs["is_latest"], gtfs["last_check_status"]), (False, "failed"))

    def test_zip_not_matching_status_version_is_not_imported(self):
        result, _ = self.run_update("test-2", zip_version="test-1")
        self.assertEqual(result.status, UpdateStatus.FAILED)
        self.assertEqual(GtfsFeed.objects.count(), 1)

    def test_missing_published_version_fails_safely(self):
        result, download = self.run_update(None)
        self.assertEqual(result.status, UpdateStatus.FAILED)
        download.assert_not_called()
        self.assertEqual(self.active_version(), "test-1")

    def test_overlapping_run_is_skipped(self):
        with sync_service.sync_lock("gtfs_update", 60):
            result, _ = self.run_update("test-2")
        self.assertEqual(result.status, UpdateStatus.SKIPPED)
        self.assertEqual(self.active_version(), "test-1")

    def test_command(self):
        out = StringIO()
        patcher, _ = patch_http({"status.json": FakeResponse(200, {"static_feed_version": "test-1"})})
        with patcher:
            call_command("import_gtfs", "--if-changed", stdout=out)
        self.assertIn("up_to_date", out.getvalue())
        patcher, _ = patch_http({"status.json": FakeResponse(500, None)})
        with patcher, self.assertRaises(CommandError):
            call_command("import_gtfs", "--if-changed")


class NextRunTests(FeedTestCase):
    def test_next_run_is_3am_india_time(self):
        before = datetime(2026, 12, 14, 21, 0, tzinfo=timezone.utc)  # 02:30 IST on the 15th
        self.assertEqual(next_run_at(before), datetime(2026, 12, 14, 21, 30, tzinfo=timezone.utc))
        exactly = datetime(2026, 12, 14, 21, 30, tzinfo=timezone.utc)
        self.assertEqual(next_run_at(exactly), datetime(2026, 12, 15, 21, 30, tzinfo=timezone.utc))


class StopLoop(BaseException):
    pass


class LoopTests(FeedTestCase):
    def run_loop(self, passes, **jobs):
        """Run the real command for ``passes`` passes; returns the Popen mock."""
        sleeps = [None] * (passes - 1) + [StopLoop()]
        ok = sync_service.SyncOutcome("success", 1)
        names = ("sync_vehicle_positions", "sync_trip_updates", "check_feed_status")
        with mock.patch.multiple(
            sync_service, **{n: jobs.get(n) or mock.Mock(return_value=ok) for n in names}
        ), mock.patch.object(sync_live_feed.time, "sleep", side_effect=sleeps), mock.patch.object(
            sync_live_feed, "close_old_connections"
        ), mock.patch.object(sync_live_feed.subprocess, "Popen") as popen:
            with self.assertRaises(StopLoop):
                call_command("sync_live_feed", "--loop", stdout=StringIO())
        return popen

    def test_loop_survives_a_crashing_sync(self):
        job = mock.Mock(side_effect=RuntimeError("database is locked"))
        with self.assertLogs(sync_live_feed.logger, "ERROR"):
            self.run_loop(3, sync_vehicle_positions=job)
        self.assertEqual(job.call_count, 3)

    def test_gtfs_check_starts_once_when_due(self):
        due = datetime(2026, 12, 14, 21, 29, tzinfo=timezone.utc)
        after = datetime(2026, 12, 14, 21, 31, tzinfo=timezone.utc)
        with mock.patch.object(sync_live_feed, "utc_now", side_effect=[due, due, after, after]):
            popen = self.run_loop(3)
        popen.assert_called_once()
        self.assertEqual(popen.call_args[0][0][-2:], ["import_gtfs", "--if-changed"])

    @override_settings(GTFS_AUTO_UPDATE=False)
    def test_gtfs_check_can_be_switched_off(self):
        due = datetime(2026, 12, 14, 21, 29, tzinfo=timezone.utc)
        after = datetime(2026, 12, 14, 21, 31, tzinfo=timezone.utc)
        with mock.patch.object(sync_live_feed, "utc_now", side_effect=[due, after, after]):
            self.run_loop(2).assert_not_called()
