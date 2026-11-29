from datetime import timedelta
from io import StringIO
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from apps.buses.tests.factories import FeedTestCase
from apps.family.auth import normalize_phone
from apps.family.models import Device, LocationPing, Membership, ShareSession

DEV_AUTH = {**settings.TRACKMATE, "PHONE_AUTH_BACKEND": "dev", "DEV_AUTH_ALLOWED": True,
            "INVITE_BASE_URL": "https://trackmate.test/invite/"}
RIDER, DAD, STRANGER = "+919999900001", "+919999900002", "+919999900003"


@override_settings(TRACKMATE=DEV_AUTH)
class TrackMateTestCase(FeedTestCase):
    def login(self, phone, name=""):
        resp = self.client.post("/api/v1/auth/phone", {"idToken": f"dev:{phone}", "name": name},
                                content_type="application/json")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def api(self, method, url, token=None, data=None):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        fn = getattr(self.client, method)
        if method in ("post", "patch", "delete"):
            return fn(url, data or {}, content_type="application/json", **headers)
        return fn(url, data or {}, **headers)

    def upload(self, token, minutes_ago=0, **point):
        when = (timezone.now() - timedelta(minutes=minutes_ago)).isoformat()
        body = {
            "installId": "install-abc-123", "deviceName": "OnePlus HD1901", "platform": "ANDROID",
            "points": [{"latitude": 17.7296, "longitude": 83.3196, "accuracy": 12, "battery": 78,
                        "charging": True, "recordedAt": when, **point}],
        }
        return self.api("post", "/api/v1/locations", token, body)

    def family_via_invite(self):
        """Rider invites Dad's number, Dad accepts -> (rider_token, dad_token)."""
        rider = self.login(RIDER, "Akash")["accessToken"]
        invite = self.api("post", "/api/v1/share/invites", rider, {"phone": "99999 00002", "relationship": "Son"})
        self.assertEqual(invite.status_code, 201, invite.content)
        token = invite.json()["link"].rsplit("/", 1)[1]
        dad = self.login(DAD, "Ravi")["accessToken"]
        accepted = self.api("post", f"/api/v1/invites/{token}/accept", dad, {"familyName": "Reddy Family"})
        self.assertEqual(accepted.status_code, 200, accepted.content)
        return rider, dad


class PhoneTests(TrackMateTestCase):
    def test_normalizes_indian_numbers(self):
        for raw in ("9876543210", "09876543210", "+91 98765 43210", "91-98765-43210"):
            self.assertEqual(normalize_phone(raw), "+919876543210", raw)
        for bad in ("12345", "", "abc", "+1"):
            self.assertIsNone(normalize_phone(bad), bad)


class AuthTests(TrackMateTestCase):
    def test_login_me_refresh_rotation_and_logout(self):
        body = self.login(RIDER, "Akash")
        self.assertEqual(body["user"], {"id": body["user"]["id"], "name": "Akash", "phone": RIDER,
                                        "email": None, "role": "USER"})
        me = self.api("get", "/api/v1/auth/me", body["accessToken"])
        self.assertEqual(me.json()["phone"], RIDER)

        refreshed = self.api("post", "/api/v1/auth/refresh", data={"refreshToken": body["refreshToken"]})
        self.assertEqual(refreshed.status_code, 200)
        # The old refresh token was rotated out
        reused = self.api("post", "/api/v1/auth/refresh", data={"refreshToken": body["refreshToken"]})
        self.assertEqual(reused.status_code, 401)

        new_refresh = refreshed.json()["refreshToken"]
        self.assertEqual(self.api("post", "/api/v1/auth/logout", data={"refreshToken": new_refresh}).status_code, 204)
        self.assertEqual(self.api("post", "/api/v1/auth/refresh", data={"refreshToken": new_refresh}).status_code, 401)

    def test_rejects_bad_tokens(self):
        bad = self.client.post("/api/v1/auth/phone", {"idToken": "nonsense"}, content_type="application/json")
        self.assertEqual(bad.status_code, 401)
        self.assertEqual(self.api("get", "/api/v1/auth/me").status_code, 401)
        self.assertEqual(self.api("get", "/api/v1/auth/me", "not-a-jwt").status_code, 401)
        # A refresh token can't be used as an access token
        refresh = self.login(RIDER)["refreshToken"]
        self.assertEqual(self.api("get", "/api/v1/auth/me", refresh).status_code, 401)

    @override_settings(TRACKMATE={**DEV_AUTH, "DEV_AUTH_ALLOWED": False}, DEBUG=False)
    def test_dev_login_refused_outside_debug(self):
        resp = self.client.post("/api/v1/auth/phone", {"idToken": f"dev:{RIDER}"}, content_type="application/json")
        self.assertEqual(resp.status_code, 401)

    @override_settings(TRACKMATE={**DEV_AUTH, "PHONE_AUTH_BACKEND": "firebase", "FIREBASE_PROJECT_ID": ""})
    def test_firebase_needs_project_id(self):
        resp = self.client.post("/api/v1/auth/phone", {"idToken": "x.y.z"}, content_type="application/json")
        self.assertEqual(resp.status_code, 401)


def _firebase_token_and_certs(project, phone, *, audience=None):
    """A token signed like Firebase does (RS256 + X.509 cert published by key id)."""
    import datetime as dt

    import jwt
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "securetoken")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now + dt.timedelta(days=1))
            .sign(key, hashes.SHA256()))
    pem_key = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    claims = {"iss": f"https://securetoken.google.com/{project}", "aud": audience or project, "sub": "uid-1",
              "iat": now, "exp": now + dt.timedelta(hours=1), "auth_time": int(now.timestamp()),
              "phone_number": phone}
    token = jwt.encode(claims, pem_key, algorithm="RS256", headers={"kid": "k1"})
    return token, {"k1": cert.public_bytes(serialization.Encoding.PEM).decode()}


@override_settings(TRACKMATE={**DEV_AUTH, "PHONE_AUTH_BACKEND": "firebase", "FIREBASE_PROJECT_ID": "vizagmove-test"})
class FirebaseAuthTests(TrackMateTestCase):
    def test_accepts_valid_firebase_phone_token(self):
        token, certs = _firebase_token_and_certs("vizagmove-test", RIDER)
        with mock.patch("apps.family.auth._firebase_public_keys", return_value=certs):
            resp = self.client.post("/api/v1/auth/phone", {"idToken": token}, content_type="application/json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["user"]["phone"], RIDER)

    def test_rejects_token_for_another_project(self):
        token, certs = _firebase_token_and_certs("vizagmove-test", RIDER, audience="someone-else")
        with mock.patch("apps.family.auth._firebase_public_keys", return_value=certs):
            resp = self.client.post("/api/v1/auth/phone", {"idToken": token}, content_type="application/json")
        self.assertEqual(resp.status_code, 401)


class InviteFlowTests(TrackMateTestCase):
    def test_rider_invites_parent_who_becomes_admin(self):
        rider = self.login(RIDER, "Akash")["accessToken"]
        invite = self.api("post", "/api/v1/share/invites", rider, {"phone": DAD, "relationship": "Son"}).json()
        self.assertTrue(invite["link"].startswith("https://trackmate.test/invite/"))
        self.assertIn("Akash wants to share their live location", invite["message"])
        token = invite["link"].rsplit("/", 1)[1]

        public = self.client.get(f"/api/v1/invites/{token}").json()
        self.assertEqual((public["fromName"], public["status"], public["toPhone"]), ("Akash", "PENDING", "+91******0002"))

        # Someone else can't accept it, even when logged in
        stranger = self.login(STRANGER)["accessToken"]
        self.assertEqual(self.api("post", f"/api/v1/invites/{token}/accept", stranger).status_code, 403)

        dad_login = self.login(DAD, "Ravi")
        self.assertEqual(dad_login["user"]["role"], "USER")
        accepted = self.api("post", f"/api/v1/invites/{token}/accept", dad_login["accessToken"],
                            {"familyName": "Reddy Family"}).json()
        self.assertEqual(accepted["family"]["name"], "Reddy Family")
        self.assertEqual(accepted["user"]["role"], "ADMIN")
        self.assertRegex(accepted["family"]["joinCode"], r"^[A-Z2-9]{3}-[A-Z2-9]{3}$")

        # Used invites can't be reused
        self.assertEqual(self.api("post", f"/api/v1/invites/{token}/accept", dad_login["accessToken"]).status_code, 409)
        status = self.api("get", "/api/v1/share/status", rider).json()
        self.assertEqual(status["families"][0]["status"], "APPROVED")
        self.assertEqual(status["families"][0]["adminName"], "Ravi")
        self.assertEqual(status["pendingInvites"], [])

    def test_cannot_invite_self_or_bad_number(self):
        rider = self.login(RIDER)["accessToken"]
        self.assertEqual(self.api("post", "/api/v1/share/invites", rider, {"phone": RIDER}).status_code, 400)
        self.assertEqual(self.api("post", "/api/v1/share/invites", rider, {"phone": "123"}).status_code, 400)

    def test_decline(self):
        rider = self.login(RIDER)["accessToken"]
        link = self.api("post", "/api/v1/share/invites", rider, {"phone": DAD}).json()["link"]
        token = link.rsplit("/", 1)[1]
        dad = self.login(DAD)["accessToken"]
        self.assertEqual(self.api("post", f"/api/v1/invites/{token}/decline", dad).status_code, 204)
        self.assertEqual(self.client.get(f"/api/v1/invites/{token}").json()["status"], "DECLINED")


class FamilyCodeFlowTests(TrackMateTestCase):
    def test_join_with_code_needs_admin_approval(self):
        dad = self.login(DAD, "Ravi")["accessToken"]
        family = self.api("post", "/api/v1/families", dad, {"name": "Reddy Family"}).json()["family"]
        rider = self.login(RIDER, "Akash")["accessToken"]

        code = family["joinCode"].replace("-", "").lower()  # typed loosely
        joined = self.api("post", "/api/v1/families/join", rider, {"code": code, "relationship": "Son"})
        self.assertEqual(joined.json()["status"], "PENDING")
        # Not approved yet: sharing can't start
        self.assertEqual(self.api("post", "/api/v1/share/start", rider, {"mode": "ALWAYS"}).status_code, 409)

        requests = self.api("get", "/api/v1/admin/requests", dad).json()
        self.assertEqual([(r["name"], r["relationship"]) for r in requests], [("Akash", "Son")])
        self.api("post", f"/api/v1/admin/requests/{requests[0]['id']}/approve", dad)
        self.assertEqual(self.api("post", "/api/v1/share/start", rider, {"mode": "ALWAYS"}).status_code, 201)

        # Regenerating the code invalidates the old one
        new = self.api("post", "/api/v1/families/mine/regenerate-code", dad).json()["family"]["joinCode"]
        self.assertNotEqual(new, family["joinCode"])
        other = self.login(STRANGER)["accessToken"]
        self.assertEqual(self.api("post", "/api/v1/families/join", other, {"code": family["joinCode"]}).status_code, 404)

    def test_one_family_per_admin(self):
        dad = self.login(DAD)["accessToken"]
        first = self.api("post", "/api/v1/families", dad, {"name": "A"}).json()["family"]
        second = self.api("post", "/api/v1/families", dad, {"name": "B"}).json()["family"]
        self.assertEqual(first["id"], second["id"])


class SharingTests(TrackMateTestCase):
    def test_admin_sees_member_only_while_sharing(self):
        rider, dad = self.family_via_invite()
        # Not sharing yet: uploads refused
        self.assertEqual(self.upload(rider).status_code, 409)

        started = self.api("post", "/api/v1/share/start", rider, {
            "mode": "TRIP", "trip": {"vehicleId": "V1", "routeNumber": "6A", "stopId": "S9", "stopName": "Simhachalam"},
        })
        self.assertEqual(started.status_code, 201)
        self.assertEqual(started.json()["trip"]["stopName"], "Simhachalam")
        resp = self.upload(rider)
        self.assertEqual(resp.json()["accepted"], 1)

        dash = self.api("get", "/api/v1/admin/map", dad).json()
        self.assertEqual(dash["stats"]["sharingMembers"], 1)
        device = dash["devices"][0]
        self.assertEqual((device["name"], device["battery"], device["charging"]), ("OnePlus HD1901", 78, True))
        self.assertTrue(device["online"] and device["locationSharing"])
        self.assertEqual(device["lastLocation"]["latitude"], 17.7296)
        self.assertEqual(device["user"]["relationship"], "Son")
        self.assertEqual(device["sharing"]["mode"], "TRIP")

        users = self.api("get", "/api/v1/admin/users", dad).json()
        akash = next(u for u in users["content"] if u["name"] == "Akash")
        self.assertEqual((akash["status"], akash["online"], akash["deviceCount"]), ("ACTIVE", True, 1))
        history = self.api("get", f"/api/v1/admin/devices/{device['id']}/locations", dad).json()
        self.assertEqual(history["totalElements"], 1)

        # Rider stops: position disappears from the dashboard, uploads refused
        self.api("post", "/api/v1/share/stop", rider)
        self.assertEqual(self.upload(rider).status_code, 409)
        device = self.api("get", "/api/v1/admin/map", dad).json()["devices"][0]
        self.assertIsNone(device["lastLocation"])
        self.assertFalse(device["online"] or device["locationSharing"])

    def test_timed_sharing_expires(self):
        rider, _ = self.family_via_invite()
        self.api("post", "/api/v1/share/start", rider, {"mode": "TIMED", "durationMinutes": 15})
        self.assertEqual(self.upload(rider).status_code, 200)
        ShareSession.objects.update(ends_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.upload(rider).status_code, 409)
        self.assertEqual(self.api("post", "/api/v1/share/start", rider, {"mode": "TIMED", "durationMinutes": 5})
                         .status_code, 400)  # below the 15 min minimum

    def test_bus_details_attached(self):
        rider, dad = self.family_via_invite()
        self.api("post", "/api/v1/share/start", rider, {"mode": "ALWAYS"})
        bus = {"vehicle_id": "V1", "registration": "AP31Z0423", "route_number": "6A", "destination": "Simhachalam",
               "current_stop": None, "next_stop": "Gopalapatnam", "next_stop_eta": "2026-11-29T10:50:00+05:30"}
        with mock.patch("apps.family.services.bus_context", return_value=bus):
            self.upload(rider, vehicleId="V1")
        device = self.api("get", "/api/v1/admin/map", dad).json()["devices"][0]
        self.assertEqual((device["bus"]["routeNumber"], device["bus"]["nextStop"]), ("6A", "Gopalapatnam"))

    def test_upload_validation(self):
        rider, _ = self.family_via_invite()
        self.api("post", "/api/v1/share/start", rider, {"mode": "ALWAYS"})
        self.assertEqual(self.upload(rider, latitude=123).status_code, 400)
        future = (timezone.now() + timedelta(hours=1)).isoformat()
        self.assertEqual(self.upload(rider, recordedAt=future).status_code, 400)
        # Points older than the retention window are dropped, not stored
        self.assertEqual(self.upload(rider, minutes_ago=60 * 25).json()["accepted"], 0)

    def test_disabled_device_hidden_and_blocked(self):
        rider, dad = self.family_via_invite()
        self.api("post", "/api/v1/share/start", rider, {"mode": "ALWAYS"})
        self.upload(rider)
        device_id = Device.objects.get().pk
        self.assertFalse(self.api("post", f"/api/v1/admin/devices/{device_id}/disable", dad).json()["enabled"])
        self.assertEqual(self.api("get", "/api/v1/admin/map", dad).json()["devices"], [])
        self.assertEqual(self.upload(rider).status_code, 409)

    def test_leave_family(self):
        rider, dad = self.family_via_invite()
        membership_id = self.api("get", "/api/v1/share/status", rider).json()["families"][0]["membershipId"]
        self.assertEqual(self.api("delete", f"/api/v1/share/families/{membership_id}", rider).status_code, 204)
        self.assertEqual(self.api("get", "/api/v1/admin/users", dad).json()["totalElements"], 1)  # only Dad left


class IsolationTests(TrackMateTestCase):
    def test_admins_only_see_their_own_family(self):
        rider, dad = self.family_via_invite()
        self.api("post", "/api/v1/share/start", rider, {"mode": "ALWAYS"})
        self.upload(rider)
        device_id = Device.objects.get().pk

        other_admin = self.login(STRANGER)["accessToken"]
        self.api("post", "/api/v1/families", other_admin, {"name": "Other"})
        self.assertEqual(self.api("get", "/api/v1/admin/map", other_admin).json()["devices"], [])
        self.assertEqual(self.api("get", f"/api/v1/admin/devices/{device_id}", other_admin).status_code, 404)
        self.assertEqual(self.api("get", f"/api/v1/admin/devices/{device_id}/locations", other_admin).status_code, 404)

        # The rider isn't an admin; nobody unauthenticated gets in
        self.assertEqual(self.api("get", "/api/v1/admin/map", rider).status_code, 403)
        self.assertEqual(self.api("get", "/api/v1/admin/map").status_code, 401)


class RetentionTests(TrackMateTestCase):
    def test_purge_command(self):
        rider, _ = self.family_via_invite()
        self.api("post", "/api/v1/share/start", rider, {"mode": "ALWAYS"})
        self.upload(rider)
        LocationPing.objects.update(recorded_at=timezone.now() - timedelta(hours=30))
        call_command("purge_locations", stdout=StringIO())
        self.assertEqual(LocationPing.objects.count(), 0)
        self.assertEqual(Membership.objects.count(), 2)  # only history is removed
