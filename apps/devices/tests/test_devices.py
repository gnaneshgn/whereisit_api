from apps.buses.tests.factories import FeedTestCase
from apps.devices.models import AppRelease, DeviceToken

TOKEN = "fGx1:APA91bH" + "a" * 140


class AppVersionTests(FeedTestCase):
    def setUp(self):
        super().setUp()
        AppRelease.objects.create(version_name="1.0.0", version_code=10000, download_url="https://example.com/1.apk")
        AppRelease.objects.create(
            version_name="1.2.0", version_code=10200, min_supported_code=10100,
            download_url="https://example.com/2.apk", release_notes="Bus alarm",
        )
        AppRelease.objects.create(  # withdrawn: never offered
            version_name="1.3.0", version_code=10300, download_url="https://example.com/3.apk", is_active=False,
        )

    def version(self, **params):
        return self.client.get("/api/app/version/", params).json()["result"]

    def test_offers_newest_active_release(self):
        body = self.version(platform="android", version_code=10100)
        self.assertEqual((body["latest_version_name"], body["latest_version_code"]), ("1.2.0", 10200))
        self.assertEqual(body["download_url"], "https://example.com/2.apk")
        self.assertTrue(body["update_available"])
        self.assertFalse(body["force_update"])

    def test_force_update_below_minimum_and_up_to_date(self):
        old = self.version(version_code=10000)
        self.assertTrue(old["update_available"] and old["force_update"])
        latest = self.version(version_code=10200)
        self.assertFalse(latest["update_available"] or latest["force_update"])

    def test_no_release_and_bad_input(self):
        self.assertIsNone(self.version(platform="ios", version_code=1))
        self.assertEqual(self.client.get("/api/app/version/", {"version_code": "x"}).status_code, 400)


class DeviceTokenTests(FeedTestCase):
    def register(self, **extra):
        return self.client.post(
            "/api/devices/register/",
            {"token": TOKEN, "platform": "android", "app_version": "1.0.0", "app_version_code": 10000, **extra},
            content_type="application/json",
        )

    def test_register_is_idempotent_and_refreshes(self):
        self.assertEqual(self.register().status_code, 201)
        self.assertEqual(self.register(app_version="1.2.0", device_model="HD1901").status_code, 200)
        self.assertEqual(DeviceToken.objects.count(), 1)
        device = DeviceToken.objects.get()
        self.assertEqual((device.app_version, device.device_model, device.is_active), ("1.2.0", "HD1901", True))

    def test_unregister_deactivates_and_register_reactivates(self):
        self.register()
        resp = self.client.post("/api/devices/unregister/", {"token": TOKEN}, content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DeviceToken.objects.get().is_active)
        self.register()
        self.assertTrue(DeviceToken.objects.get().is_active)

    def test_rejects_invalid_tokens(self):
        self.assertEqual(self.register(token="short").status_code, 400)
        self.assertEqual(self.register(token="bad token with spaces" * 3).status_code, 400)
        self.assertEqual(self.register(platform="windows").status_code, 400)
        self.assertEqual(DeviceToken.objects.count(), 0)
