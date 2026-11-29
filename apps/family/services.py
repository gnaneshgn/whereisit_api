"""Business rules for families, invites, sharing sessions and location uploads."""
from __future__ import annotations

import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import exceptions

from apps.family.models import (
    Account,
    Device,
    Family,
    InviteStatus,
    LocationPing,
    MemberRole,
    Membership,
    MemberStatus,
    ShareInvite,
    ShareMode,
    ShareSession,
)

logger = logging.getLogger(__name__)

# No 0/O/1/I/L: codes are read out over the phone
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
TRIP_MAX_HOURS = 4  # a forgotten "this trip" share still ends
TIMED_MIN, TIMED_MAX, TIMED_DEFAULT = 15, 12 * 60, 60


def cfg(key):
    return settings.TRACKMATE[key]


class Conflict(exceptions.APIException):
    status_code = 409
    default_detail = "Conflict."


# ---------------------------------------------------------------------------
# Families & codes
# ---------------------------------------------------------------------------
def _new_join_code() -> str:
    while True:
        raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        code = f"{raw[:3]}-{raw[3:]}"
        if not Family.objects.filter(join_code=code).exists():
            return code


def normalize_code(code) -> str:
    raw = "".join(ch for ch in str(code or "").upper() if ch.isalnum())
    return f"{raw[:3]}-{raw[3:]}" if len(raw) == 6 else ""


def admin_family(account: Account) -> Family | None:
    return Family.objects.filter(admin=account).order_by("created_at").first()


@transaction.atomic
def create_family(account: Account, name: str) -> Family:
    """One family per admin: returns the existing one if already created."""
    family = admin_family(account)
    if family:
        return family
    family = Family.objects.create(name=name.strip() or "My family", admin=account, join_code=_new_join_code())
    Membership.objects.create(
        family=family, account=account, role=MemberRole.ADMIN, status=MemberStatus.APPROVED,
        relationship="Admin", approved_at=timezone.now(),
    )
    return family


def regenerate_code(family: Family) -> Family:
    family.join_code = _new_join_code()
    family.save(update_fields=["join_code"])
    return family


def join_with_code(account: Account, code: str, relationship: str) -> Membership:
    family = Family.objects.filter(join_code=normalize_code(code)).first()
    if family is None:
        raise exceptions.NotFound("No family has this code. Check it with your family admin.")
    membership, created = Membership.objects.get_or_create(
        family=family, account=account, defaults={"relationship": relationship.strip()},
    )
    if not created and membership.status == MemberStatus.PENDING and relationship.strip():
        membership.relationship = relationship.strip()
        membership.save(update_fields=["relationship"])
    return membership


def approve(membership: Membership) -> Membership:
    membership.status = MemberStatus.APPROVED
    membership.approved_at = timezone.now()
    membership.save(update_fields=["status", "approved_at"])
    return membership


# ---------------------------------------------------------------------------
# Invites (rider -> family member's phone)
# ---------------------------------------------------------------------------
def create_invite(account: Account, phone: str, relationship: str) -> ShareInvite:
    if phone == account.phone:
        raise exceptions.ValidationError({"phone": "You can't invite your own number."})
    # Re-inviting the same number replaces the old link
    ShareInvite.objects.filter(from_account=account, to_phone=phone, status=InviteStatus.PENDING).update(
        status=InviteStatus.CANCELLED,
    )
    return ShareInvite.objects.create(
        token=secrets.token_urlsafe(24), from_account=account, to_phone=phone,
        relationship=relationship.strip(), expires_at=timezone.now() + timedelta(days=cfg("INVITE_DAYS")),
    )


def invite_link(invite: ShareInvite) -> str:
    return f"{cfg('INVITE_BASE_URL')}{invite.token}"


def invite_message(invite: ShareInvite) -> str:
    return (
        f"{invite.from_account.display_name} wants to share their live location with you on TrackMate "
        f"while travelling, so you know where they are. Open this link and sign in with this phone "
        f"number to accept: {invite_link(invite)}"
    )


@transaction.atomic
def accept_invite(invite: ShareInvite, account: Account, family_name: str = "") -> Membership:
    if not invite.is_open:
        raise Conflict("This invite has expired or was already used. Ask them to send a new one.")
    if invite.to_phone != account.phone:
        raise exceptions.PermissionDenied("This invite was sent to a different phone number.")
    if invite.from_account_id == account.pk:
        raise exceptions.ValidationError("You can't accept your own invite.")
    family = create_family(account, family_name or f"{account.display_name}'s family")
    membership, _ = Membership.objects.get_or_create(
        family=family, account=invite.from_account, defaults={"relationship": invite.relationship},
    )
    if invite.relationship and not membership.relationship:
        membership.relationship = invite.relationship
    # The admin accepting the rider's own invite is the approval
    membership.status = MemberStatus.APPROVED
    membership.approved_at = membership.approved_at or timezone.now()
    membership.save()
    invite.status = InviteStatus.ACCEPTED
    invite.family = family
    invite.responded_at = timezone.now()
    invite.save(update_fields=["status", "family", "responded_at"])
    return membership


def decline_invite(invite: ShareInvite, account: Account) -> None:
    if invite.to_phone != account.phone:
        raise exceptions.PermissionDenied("This invite was sent to a different phone number.")
    if invite.status == InviteStatus.PENDING:
        invite.status = InviteStatus.DECLINED
        invite.responded_at = timezone.now()
        invite.save(update_fields=["status", "responded_at"])


# ---------------------------------------------------------------------------
# Sharing sessions (the member's consent)
# ---------------------------------------------------------------------------
def active_session(account: Account, now=None) -> ShareSession | None:
    now = now or timezone.now()
    return (
        ShareSession.objects.filter(account=account, stopped_at=None)
        .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now))
        .first()
    )


@transaction.atomic
def start_sharing(account: Account, mode: str, minutes: int | None = None, trip: dict | None = None) -> ShareSession:
    now = timezone.now()
    ShareSession.objects.filter(account=account, stopped_at=None).update(stopped_at=now)
    ends_at = None
    if mode == ShareMode.TIMED:
        ends_at = now + timedelta(minutes=minutes or TIMED_DEFAULT)
    elif mode == ShareMode.TRIP:
        ends_at = now + timedelta(hours=TRIP_MAX_HOURS)
    return ShareSession.objects.create(account=account, mode=mode, ends_at=ends_at, trip=trip or None)


def stop_sharing(account: Account) -> int:
    return ShareSession.objects.filter(account=account, stopped_at=None).update(stopped_at=timezone.now())


# ---------------------------------------------------------------------------
# Location upload
# ---------------------------------------------------------------------------
def bus_context(vehicle_id: str | None, now) -> dict | None:
    """Live details of the bus the member is on: route, next stop, ETA."""
    if not vehicle_id:
        return None
    from apps.buses import selectors as bus_selectors
    from apps.buses.serializers import usable_progress

    bus = bus_selectors.get_bus(str(vehicle_id))
    if bus is None:
        return {"vehicle_id": str(vehicle_id)}
    progress = usable_progress(bus, now) or {}
    nxt = progress.get("next_stop") or {}
    current = progress.get("current_stop") or {}
    return {
        "vehicle_id": bus.vehicle_id,
        "registration": bus.registration_number,
        "route_number": bus.route_number,
        "destination": bus.destination,
        "current_stop": current.get("stop_name"),
        "next_stop": nxt.get("stop_name"),
        "next_stop_eta": nxt.get("expected_arrival"),
    }


def _purge_old_pings(now) -> None:
    """Delete history past the retention window (at most every 10 minutes)."""
    if cache.add("trackmate:purge-lock", 1, 600):
        cutoff = now - timedelta(hours=cfg("LOCATION_RETENTION_HOURS"))
        deleted, _ = LocationPing.objects.filter(recorded_at__lt=cutoff).delete()
        if deleted:
            logger.info("trackmate purged %s old location points", deleted)


@transaction.atomic
def record_locations(account: Account, device_info: dict, points: list[dict]) -> dict:
    now = timezone.now()
    session = active_session(account, now)
    if session is None:
        raise Conflict("Location sharing is off. Start sharing to send your location.")
    device, _ = Device.objects.get_or_create(
        account=account, install_id=device_info["install_id"],
        defaults={"name": device_info.get("name", ""), "platform": device_info.get("platform") or "ANDROID"},
    )
    if not device.enabled:
        raise Conflict("Your family admin has turned off this device.")

    cutoff = now - timedelta(hours=cfg("LOCATION_RETENTION_HOURS"))
    points = sorted((p for p in points if p["recorded_at"] >= cutoff), key=lambda p: p["recorded_at"])
    latest_bus = None
    rows = []
    for p in points:
        bus = bus_context(p.get("vehicle_id"), now) if p.get("vehicle_id") else None
        latest_bus = bus if p is points[-1] else latest_bus
        rows.append(LocationPing(
            device=device, latitude=p["latitude"], longitude=p["longitude"], accuracy=p.get("accuracy"),
            battery=p.get("battery"), charging=p.get("charging"), bus=bus, recorded_at=p["recorded_at"],
        ))
    LocationPing.objects.bulk_create(rows)

    if device_info.get("name"):
        device.name = device_info["name"]
    device.last_seen_at = now
    if points:
        last = points[-1]
        if device.last_recorded_at is None or last["recorded_at"] >= device.last_recorded_at:
            device.last_latitude, device.last_longitude = last["latitude"], last["longitude"]
            device.last_accuracy, device.last_recorded_at = last.get("accuracy"), last["recorded_at"]
            device.battery = last.get("battery", device.battery)
            device.charging = last.get("charging", device.charging)
            device.bus = latest_bus
    device.save()
    _purge_old_pings(now)
    return {
        "accepted": len(rows),
        "sharing": True,
        "mode": session.mode,
        "endsAt": session.ends_at.isoformat() if session.ends_at else None,
    }


# ---------------------------------------------------------------------------
# What an admin may see
# ---------------------------------------------------------------------------
def visible_memberships(admin: Account):
    """Approved memberships in families this account administers."""
    return Membership.objects.filter(family__admin=admin, status=MemberStatus.APPROVED).select_related(
        "account", "family",
    )


def visible_devices(admin: Account):
    account_ids = visible_memberships(admin).values("account_id")
    return Device.objects.filter(account_id__in=account_ids).select_related("account")


def is_online(device: Device, now) -> bool:
    return bool(device.last_seen_at and (now - device.last_seen_at).total_seconds() <= cfg("ONLINE_SECONDS"))
