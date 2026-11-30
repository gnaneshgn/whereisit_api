"""Input validation + output shaping. Output keys follow the TrackMate dashboard contract (camelCase)."""
from __future__ import annotations

from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

from apps.family import services
from apps.family.auth import normalize_phone
from apps.family.models import Account, Device, MemberRole, Platform, ShareMode


def iso(dt):
    return dt.isoformat() if dt else None


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------
class PhoneField(serializers.CharField):
    def to_internal_value(self, data):
        phone = normalize_phone(super().to_internal_value(data))
        if not phone:
            raise serializers.ValidationError("Enter a valid mobile number.")
        return phone


class PhoneLoginSerializer(serializers.Serializer):
    idToken = serializers.CharField(max_length=4096)
    name = serializers.CharField(max_length=80, required=False, allow_blank=True, default="")


class RefreshSerializer(serializers.Serializer):
    refreshToken = serializers.CharField(max_length=2048)


class ProfileSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=80)


class FamilyCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=80, required=False, allow_blank=True, default="")


class JoinFamilySerializer(serializers.Serializer):
    code = serializers.CharField(max_length=20)
    relationship = serializers.CharField(max_length=40, required=False, allow_blank=True, default="")


class InviteCreateSerializer(serializers.Serializer):
    phone = PhoneField(max_length=20)
    relationship = serializers.CharField(max_length=40, required=False, allow_blank=True, default="")


class InviteAcceptSerializer(serializers.Serializer):
    familyName = serializers.CharField(max_length=80, required=False, allow_blank=True, default="")


class TripSerializer(serializers.Serializer):
    vehicleId = serializers.CharField(max_length=64, required=False, allow_blank=True)
    routeNumber = serializers.CharField(max_length=32, required=False, allow_blank=True)
    stopId = serializers.CharField(max_length=64, required=False, allow_blank=True)
    stopName = serializers.CharField(max_length=120, required=False, allow_blank=True)


class StartSharingSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=ShareMode.choices)
    durationMinutes = serializers.IntegerField(
        min_value=services.TIMED_MIN, max_value=services.TIMED_MAX, required=False, allow_null=True,
    )
    trip = TripSerializer(required=False, allow_null=True)

    def to_trip(self):
        trip = self.validated_data.get("trip") or {}
        return {
            "vehicle_id": trip.get("vehicleId") or None, "route_number": trip.get("routeNumber") or None,
            "stop_id": trip.get("stopId") or None, "stop_name": trip.get("stopName") or None,
        } if trip else None


class PointSerializer(serializers.Serializer):
    latitude = serializers.FloatField(min_value=-90, max_value=90)
    longitude = serializers.FloatField(min_value=-180, max_value=180)
    accuracy = serializers.FloatField(min_value=0, max_value=100000, required=False, allow_null=True)
    battery = serializers.IntegerField(min_value=0, max_value=100, required=False, allow_null=True)
    charging = serializers.BooleanField(required=False, allow_null=True)
    vehicleId = serializers.CharField(max_length=64, required=False, allow_blank=True, allow_null=True)
    recordedAt = serializers.DateTimeField()

    def validate_recordedAt(self, value):
        if value > timezone.now() + timedelta(minutes=5):
            raise serializers.ValidationError("recordedAt is in the future.")
        return value


class LocationUploadSerializer(serializers.Serializer):
    installId = serializers.RegexField(r"^[A-Za-z0-9_\-]{8,64}$")
    deviceName = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    platform = serializers.ChoiceField(choices=Platform.choices, required=False, default=Platform.ANDROID)
    points = PointSerializer(many=True, allow_empty=False)

    def validate_points(self, value):
        limit = services.cfg("MAX_POINTS_PER_UPLOAD")
        if len(value) > limit:
            raise serializers.ValidationError(f"At most {limit} points per upload.")
        return value

    def device_info(self):
        d = self.validated_data
        return {"install_id": d["installId"], "name": d["deviceName"], "platform": d["platform"]}

    def points_data(self):
        return [
            {
                "latitude": p["latitude"], "longitude": p["longitude"], "accuracy": p.get("accuracy"),
                "battery": p.get("battery"), "charging": p.get("charging"),
                "vehicle_id": p.get("vehicleId") or None, "recorded_at": p["recordedAt"],
            }
            for p in self.validated_data["points"]
        ]


class PageQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(min_value=0, required=False, default=0)
    size = serializers.IntegerField(min_value=1, max_value=200, required=False, default=10)
    search = serializers.CharField(max_length=80, required=False, allow_blank=True, default="")


class UserListQuerySerializer(PageQuerySerializer):
    status = serializers.ChoiceField(choices=["online", "offline"], required=False)


class DeviceListQuerySerializer(PageQuerySerializer):
    status = serializers.ChoiceField(choices=["enabled", "disabled"], required=False)


class HistoryQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(min_value=0, required=False, default=0)
    size = serializers.IntegerField(min_value=1, max_value=1000, required=False, default=500)
    # The view maps the ?from= / ?to= query params onto these ("from" is a Python keyword)
    start = serializers.DateTimeField(required=False)
    end = serializers.DateTimeField(required=False)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def paged(items, total, page, size) -> dict:
    return {
        "content": items, "page": page, "size": size, "totalElements": total,
        "totalPages": (total + size - 1) // size if size else 0,
    }


def account_dict(account: Account) -> dict:
    is_admin = services.admin_family(account) is not None
    return {
        "id": account.pk, "name": account.display_name, "phone": account.phone, "email": None,
        "role": "ADMIN" if is_admin else "USER",
    }


def family_dict(family, pending=None) -> dict:
    members = family.memberships.filter(status="APPROVED").count()
    return {
        "id": family.pk, "name": family.name, "joinCode": family.join_code,
        "admin": {"id": family.admin_id, "name": family.admin.display_name},
        "memberCount": members,
        "pendingCount": pending if pending is not None else family.memberships.filter(status="PENDING").count(),
    }


def session_dict(session) -> dict | None:
    if session is None:
        return None
    trip = session.trip or {}
    return {
        "id": session.pk, "mode": session.mode, "startedAt": iso(session.started_at), "endsAt": iso(session.ends_at),
        "trip": {
            "vehicleId": trip.get("vehicle_id"), "routeNumber": trip.get("route_number"),
            "stopId": trip.get("stop_id"), "stopName": trip.get("stop_name"),
        } if trip else None,
    }


def bus_dict(bus) -> dict | None:
    if not bus:
        return None
    return {
        "vehicleId": bus.get("vehicle_id"), "registration": bus.get("registration"),
        "routeNumber": bus.get("route_number"), "destination": bus.get("destination"),
        "currentStop": bus.get("current_stop"), "nextStop": bus.get("next_stop"),
        "nextStopEta": bus.get("next_stop_eta"),
    }


def device_dict(device: Device, membership, session, now) -> dict:
    """A member's device as the admin sees it. Position only while the member is sharing."""
    sharing = session is not None and device.enabled
    return {
        "id": device.pk,
        "name": device.name or "Phone",
        "platform": device.platform,
        "enabled": device.enabled,
        "locationSharing": sharing,
        "battery": device.battery,
        "charging": device.charging,
        "lastSeen": iso(device.last_seen_at),
        "online": sharing and services.is_online(device, now),
        "sharing": session_dict(session) if sharing else None,
        "bus": bus_dict(device.bus) if sharing else None,
        "user": {
            "id": device.account_id, "name": device.account.display_name, "email": None,
            "phone": device.account.phone, "relationship": membership.relationship if membership else "",
        },
        "lastLocation": {
            "latitude": device.last_latitude, "longitude": device.last_longitude,
            "accuracy": device.last_accuracy, "recordedAt": iso(device.last_recorded_at),
        } if sharing and device.last_latitude is not None else None,
    }


def member_dict(membership, devices, session, now) -> dict:
    last_seen = max((d.last_seen_at for d in devices if d.last_seen_at), default=None)
    sharing = session is not None
    return {
        "id": membership.account_id,
        "membershipId": membership.pk,
        "name": membership.account.display_name,
        "email": None,
        "phone": membership.account.phone,
        "relationship": membership.relationship,
        "role": membership.role,
        # The member is active in the family whether or not they share right now ("INACTIVE" = disabled in the UI)
        "status": "ACTIVE",
        "locationSharing": sharing,
        "sharing": session_dict(session),
        "deviceCount": len(devices),
        "lastSeen": iso(last_seen),
        "online": sharing and any(services.is_online(d, now) for d in devices),
    }


def pending_dict(membership) -> dict:
    return {
        "id": membership.pk, "name": membership.account.display_name, "phone": membership.account.phone,
        "relationship": membership.relationship, "requestedAt": iso(membership.created_at),
    }


def is_admin_role(membership) -> bool:
    return membership.role == MemberRole.ADMIN
