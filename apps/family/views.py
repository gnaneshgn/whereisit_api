"""
TrackMate API (/api/v1/...).

  auth/*            phone OTP login -> our access/refresh tokens (dashboard + VizagMove)
  share/*, locations  the rider (VizagMove): invites, family code, start/stop sharing, upload
  invites/<token>/*   the family member opening an invite link
  families/*        the family admin's family and join code
  admin/*           the TrackMate dashboard (only the admin's own family)
"""
from __future__ import annotations

from datetime import timedelta

from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import exceptions, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from rest_framework.views import APIView

from apps.family import serializers as s
from apps.family import services
from apps.family.auth import (
    AccountJWTAuthentication,
    IsAccount,
    PhoneAuthError,
    PublicBearerAuthentication,
    issue_tokens,
    revoke_refresh_token,
    rotate_refresh_token,
    verify_phone_token,
)
from apps.family.models import (
    Account,
    Device,
    InviteStatus,
    LocationPing,
    MemberRole,
    Membership,
    MemberStatus,
    ShareInvite,
    ShareSession,
)


# ---------------------------------------------------------------------------
# Base classes & throttles
# ---------------------------------------------------------------------------
class LoginThrottle(AnonRateThrottle):
    scope = "trackmate_login"
    rate = "10/min"


class InviteThrottle(UserRateThrottle):
    scope = "trackmate_invite"
    rate = "30/day"


class UploadThrottle(UserRateThrottle):
    scope = "trackmate_upload"
    rate = "600/hour"


class AccountView(APIView):
    authentication_classes = [AccountJWTAuthentication]
    permission_classes = [IsAccount]


class AdminView(AccountView):
    """Only the head of a family; everything is limited to their own family."""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.family = services.admin_family(request.user)
        if self.family is None:
            raise exceptions.PermissionDenied("Only a family admin can open the TrackMate dashboard.")


def active_sessions(account_ids, now) -> dict:
    sessions = (
        ShareSession.objects.filter(account_id__in=list(account_ids), stopped_at=None)
        .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now))
        .order_by("account_id", "-started_at")
    )
    out = {}
    for session in sessions:
        out.setdefault(session.account_id, session)
    return out


def validated(serializer_class, data):
    serializer = serializer_class(data=data)
    serializer.is_valid(raise_exception=True)
    return serializer


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
class PhoneLoginView(APIView):
    """POST /api/v1/auth/phone {idToken, name?} -> {accessToken, refreshToken, user}"""

    authentication_classes = [PublicBearerAuthentication]
    permission_classes = [AllowAny]
    throttle_classes = [LoginThrottle]

    def post(self, request):
        data = validated(s.PhoneLoginSerializer, request.data).validated_data
        try:
            phone = verify_phone_token(data["idToken"])
        except PhoneAuthError as exc:
            raise exceptions.AuthenticationFailed(str(exc))
        account, _ = Account.objects.get_or_create(phone=phone)
        if data["name"].strip():
            account.name = data["name"].strip()
        account.last_login_at = timezone.now()
        account.save()
        return Response({**issue_tokens(account), "user": s.account_dict(account)})


class RefreshView(APIView):
    authentication_classes = [PublicBearerAuthentication]
    permission_classes = [AllowAny]
    throttle_classes = [LoginThrottle]

    def post(self, request):
        data = validated(s.RefreshSerializer, request.data).validated_data
        return Response(rotate_refresh_token(data["refreshToken"]))


class LogoutView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        data = validated(s.RefreshSerializer, request.data).validated_data
        revoke_refresh_token(data["refreshToken"])
        return Response(status=status.HTTP_204_NO_CONTENT)


class MeView(AccountView):
    def get(self, request):
        return Response(s.account_dict(request.user))

    def patch(self, request):
        data = validated(s.ProfileSerializer, request.data).validated_data
        request.user.name = data["name"].strip()
        request.user.save(update_fields=["name"])
        return Response(s.account_dict(request.user))


# ---------------------------------------------------------------------------
# Rider (VizagMove)
# ---------------------------------------------------------------------------
class ShareStatusView(AccountView):
    """GET /api/v1/share/status: am I sharing, with which families, which invites are open."""

    def get(self, request):
        account = request.user
        memberships = Membership.objects.filter(account=account).exclude(role=MemberRole.ADMIN).select_related(
            "family__admin",
        )
        invites = ShareInvite.objects.filter(from_account=account, status=InviteStatus.PENDING,
                                             expires_at__gt=timezone.now())
        return Response({
            "sharing": s.session_dict(services.active_session(account)),
            "families": [
                {
                    "membershipId": m.pk, "familyName": m.family.name, "adminName": m.family.admin.display_name,
                    "relationship": m.relationship, "status": m.status,
                }
                for m in memberships
            ],
            "pendingInvites": [
                {"id": i.pk, "phone": i.to_phone, "relationship": i.relationship, "expiresAt": s.iso(i.expires_at)}
                for i in invites
            ],
        })


class ShareStartView(AccountView):
    """POST /api/v1/share/start {mode: TRIP|TIMED|ALWAYS, durationMinutes?, trip?}"""

    def post(self, request):
        serializer = validated(s.StartSharingSerializer, request.data)
        approved = Membership.objects.filter(account=request.user, status=MemberStatus.APPROVED).exclude(
            role=MemberRole.ADMIN,
        )
        if not approved.exists():
            raise services.Conflict("Add a family member first: invite them or enter their family code.")
        session = services.start_sharing(
            request.user, serializer.validated_data["mode"],
            minutes=serializer.validated_data.get("durationMinutes"), trip=serializer.to_trip(),
        )
        return Response(s.session_dict(session), status=status.HTTP_201_CREATED)


class ShareStopView(AccountView):
    def post(self, request):
        services.stop_sharing(request.user)
        return Response({"sharing": None})


class InviteCreateView(AccountView):
    """POST /api/v1/share/invites {phone, relationship} -> link + ready-to-send message"""

    throttle_classes = [InviteThrottle]

    def post(self, request):
        data = validated(s.InviteCreateSerializer, request.data).validated_data
        invite = services.create_invite(request.user, data["phone"], data["relationship"])
        return Response({
            "id": invite.pk, "phone": invite.to_phone, "link": services.invite_link(invite),
            "message": services.invite_message(invite), "expiresAt": s.iso(invite.expires_at),
        }, status=status.HTTP_201_CREATED)


class JoinFamilyView(AccountView):
    """POST /api/v1/families/join {code, relationship} -> waits for the admin's approval"""

    def post(self, request):
        data = validated(s.JoinFamilySerializer, request.data).validated_data
        membership = services.join_with_code(request.user, data["code"], data["relationship"])
        return Response({
            "membershipId": membership.pk, "familyName": membership.family.name,
            "adminName": membership.family.admin.display_name, "status": membership.status,
        }, status=status.HTTP_201_CREATED)


class LeaveFamilyView(AccountView):
    def delete(self, request, membership_id):
        membership = get_object_or_404(Membership, pk=membership_id, account=request.user)
        if membership.role == MemberRole.ADMIN:
            raise exceptions.ValidationError("The family admin can't leave their own family.")
        membership.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class LocationUploadView(AccountView):
    """POST /api/v1/locations {installId, deviceName, platform, points: [...]}. 409 when not sharing."""

    throttle_classes = [UploadThrottle]

    def post(self, request):
        serializer = validated(s.LocationUploadSerializer, request.data)
        return Response(services.record_locations(request.user, serializer.device_info(), serializer.points_data()))


# ---------------------------------------------------------------------------
# Invite links (family member)
# ---------------------------------------------------------------------------
class InviteDetailView(APIView):
    """GET /api/v1/invites/<token>: what the link is about (no login needed to read it)."""

    permission_classes = [AllowAny]

    def get(self, request, token):
        invite = get_object_or_404(ShareInvite.objects.select_related("from_account"), token=token)
        return Response({
            "fromName": invite.from_account.display_name,
            "relationship": invite.relationship,
            "toPhone": f"{invite.to_phone[:3]}******{invite.to_phone[-4:]}",
            "status": invite.status if invite.status != InviteStatus.PENDING or invite.is_open else "EXPIRED",
            "expiresAt": s.iso(invite.expires_at),
        })


class InviteAcceptView(AccountView):
    def post(self, request, token):
        data = validated(s.InviteAcceptSerializer, request.data).validated_data
        invite = get_object_or_404(ShareInvite, token=token)
        membership = services.accept_invite(invite, request.user, data["familyName"])
        return Response({"family": s.family_dict(membership.family), "user": s.account_dict(request.user)})


class InviteDeclineView(AccountView):
    def post(self, request, token):
        services.decline_invite(get_object_or_404(ShareInvite, token=token), request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Family admin
# ---------------------------------------------------------------------------
class FamilyView(AccountView):
    """GET /api/v1/families/mine · POST /api/v1/families {name} (become the head of a family)"""

    def get(self, request):
        family = services.admin_family(request.user)
        return Response({"family": s.family_dict(family) if family else None})

    def post(self, request):
        data = validated(s.FamilyCreateSerializer, request.data).validated_data
        family = services.create_family(request.user, data["name"] or f"{request.user.display_name}'s family")
        return Response({"family": s.family_dict(family), "user": s.account_dict(request.user)},
                        status=status.HTTP_201_CREATED)


class RegenerateCodeView(AdminView):
    def post(self, request):
        return Response({"family": s.family_dict(services.regenerate_code(self.family))})


class AdminRequestsView(AdminView):
    """GET /api/v1/admin/requests: people who entered the family code, waiting for approval."""

    def get(self, request):
        pending = Membership.objects.filter(family=self.family, status=MemberStatus.PENDING).select_related("account")
        return Response([s.pending_dict(m) for m in pending.order_by("created_at")])


class AdminRequestActionView(AdminView):
    def post(self, request, membership_id, action):
        membership = get_object_or_404(Membership, pk=membership_id, family=self.family, status=MemberStatus.PENDING)
        if action == "approve":
            services.approve(membership)
            return Response({"approved": True})
        membership.delete()
        return Response({"approved": False})


class AdminMapView(AdminView):
    """GET /api/v1/admin/map -> {stats, devices}"""

    def get(self, request):
        now = timezone.now()
        memberships = {m.account_id: m for m in services.visible_memberships(request.user)}
        devices = list(services.visible_devices(request.user).filter(enabled=True))
        sessions = active_sessions(memberships.keys(), now)
        rows = [s.device_dict(d, memberships.get(d.account_id), sessions.get(d.account_id), now) for d in devices]
        online = sum(1 for r in rows if r["online"])
        return Response({
            "stats": {
                "totalMembers": len(memberships), "activeDevices": len(rows),
                "onlineDevices": online, "offlineDevices": len(rows) - online,
                "sharingMembers": len(sessions),
            },
            "family": s.family_dict(self.family),
            "devices": rows,
        })


class AdminUsersView(AdminView):
    """GET /api/v1/admin/users?search=&status=online|offline&page=&size="""

    def get(self, request):
        q = validated(s.UserListQuerySerializer, request.query_params).validated_data
        now = timezone.now()
        memberships = list(services.visible_memberships(request.user).filter(family=self.family))
        if q["search"]:
            term = q["search"].lower()
            memberships = [
                m for m in memberships
                if term in m.account.display_name.lower() or term in m.account.phone or term in m.relationship.lower()
            ]
        devices = {}
        for d in Device.objects.filter(account_id__in=[m.account_id for m in memberships]):
            devices.setdefault(d.account_id, []).append(d)
        sessions = active_sessions([m.account_id for m in memberships], now)
        rows = [s.member_dict(m, devices.get(m.account_id, []), sessions.get(m.account_id), now) for m in memberships]
        if q.get("status"):
            want = q["status"] == "online"
            rows = [r for r in rows if r["online"] == want]
        rows.sort(key=lambda r: (not r["online"], r["name"].lower()))
        start = q["page"] * q["size"]
        return Response(s.paged(rows[start:start + q["size"]], len(rows), q["page"], q["size"]))


class AdminUserDetailView(AdminView):
    def delete(self, request, account_id):
        membership = get_object_or_404(Membership, family=self.family, account_id=account_id)
        if membership.role == MemberRole.ADMIN:
            raise exceptions.ValidationError("You can't remove yourself as admin.")
        membership.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _admin_device(view, device_id):
    device = get_object_or_404(services.visible_devices(view.request.user), pk=device_id)
    membership = services.visible_memberships(view.request.user).filter(account_id=device.account_id).first()
    return device, membership


class AdminDevicesView(AdminView):
    """GET /api/v1/admin/devices?search=&status=enabled|disabled&page=&size="""

    def get(self, request):
        q = validated(s.DeviceListQuerySerializer, request.query_params).validated_data
        now = timezone.now()
        memberships = {m.account_id: m for m in services.visible_memberships(request.user)}
        qs = services.visible_devices(request.user)
        if q.get("status"):
            qs = qs.filter(enabled=q["status"] == "enabled")
        if q["search"]:
            qs = qs.filter(Q(name__icontains=q["search"]) | Q(account__name__icontains=q["search"])
                           | Q(account__phone__icontains=q["search"]))
        total = qs.count()
        start = q["page"] * q["size"]
        page = list(qs.order_by("-last_seen_at", "pk")[start:start + q["size"]])
        sessions = active_sessions({d.account_id for d in page}, now)
        rows = [s.device_dict(d, memberships.get(d.account_id), sessions.get(d.account_id), now) for d in page]
        return Response(s.paged(rows, total, q["page"], q["size"]))


class AdminDeviceDetailView(AdminView):
    def get(self, request, device_id):
        now = timezone.now()
        device, membership = _admin_device(self, device_id)
        session = active_sessions([device.account_id], now).get(device.account_id)
        return Response(s.device_dict(device, membership, session, now))


class AdminDeviceToggleView(AdminView):
    def post(self, request, device_id, action):
        now = timezone.now()
        device, membership = _admin_device(self, device_id)
        device.enabled = action == "enable"
        device.save(update_fields=["enabled"])
        session = active_sessions([device.account_id], now).get(device.account_id)
        return Response(s.device_dict(device, membership, session, now))


class AdminDeviceLocationsView(AdminView):
    """GET /api/v1/admin/devices/<id>/locations?from=&to=&page=&size= (oldest first, last 24 h kept)"""

    def get(self, request, device_id):
        device, _ = _admin_device(self, device_id)
        params = request.query_params
        q = validated(s.HistoryQuerySerializer, {
            "page": params.get("page", 0), "size": params.get("size", 500),
            **({"start": params["from"]} if params.get("from") else {}),
            **({"end": params["to"]} if params.get("to") else {}),
        }).validated_data
        now = timezone.now()
        pings = LocationPing.objects.filter(
            device=device, recorded_at__gte=q.get("start") or now - timedelta(hours=24),
            recorded_at__lte=q.get("end") or now,
        ).order_by("recorded_at")
        total = pings.count()
        start = q["page"] * q["size"]
        rows = [
            {
                "id": p.pk, "latitude": p.latitude, "longitude": p.longitude, "accuracy": p.accuracy,
                "battery": p.battery, "charging": p.charging, "recordedAt": s.iso(p.recorded_at),
                "bus": s.bus_dict(p.bus),
            }
            for p in pings[start:start + q["size"]]
        ]
        return Response(s.paged(rows, total, q["page"], q["size"]))
