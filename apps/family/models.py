"""
TrackMate family location sharing.

A rider (VizagMove user) chooses to share their location with family. The head of
the family is the family admin and watches members on the TrackMate dashboard.

Consent rules enforced here:
  * locations are accepted only while the member has an active ShareSession they started;
  * the admin sees a member's position only while that member is sharing;
  * history is deleted after TRACKMATE.LOCATION_RETENTION_HOURS.
"""
from django.db import models
from django.utils import timezone


class Account(models.Model):
    """A person, identified by a verified phone number (E.164)."""

    phone = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=80, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    last_login_at = models.DateTimeField(null=True, blank=True)

    # DRF treats request.user as authenticated when this is True
    is_authenticated = True
    is_anonymous = False

    def __str__(self):
        return self.name or self.masked_phone

    @property
    def masked_phone(self):
        return f"{self.phone[:3]}******{self.phone[-4:]}" if len(self.phone) > 7 else self.phone

    @property
    def display_name(self):
        return self.name or self.masked_phone


class RefreshToken(models.Model):
    """Issued refresh tokens, so logout / rotation can revoke them."""

    jti = models.CharField(max_length=64, unique=True)
    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="refresh_tokens")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)


class Family(models.Model):
    name = models.CharField(max_length=80)
    admin = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="administered_families")
    join_code = models.CharField(max_length=12, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name_plural = "families"

    def __str__(self):
        return self.name


class MemberRole(models.TextChoices):
    ADMIN = "ADMIN", "Admin"
    MEMBER = "MEMBER", "Member"


class MemberStatus(models.TextChoices):
    PENDING = "PENDING", "Waiting for admin approval"
    APPROVED = "APPROVED", "Approved"


class Membership(models.Model):
    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name="memberships")
    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=10, choices=MemberRole.choices, default=MemberRole.MEMBER)
    status = models.CharField(max_length=10, choices=MemberStatus.choices, default=MemberStatus.PENDING)
    # The member's relationship to the admin, e.g. "Son", "Daughter", "Spouse"
    relationship = models.CharField(max_length=40, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["family", "account"], name="unique_family_member")]

    def __str__(self):
        return f"{self.account} in {self.family} ({self.status})"


class InviteStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    ACCEPTED = "ACCEPTED", "Accepted"
    DECLINED = "DECLINED", "Declined"
    CANCELLED = "CANCELLED", "Cancelled"


class ShareInvite(models.Model):
    """A rider asks a family member (by phone) to watch their location."""

    token = models.CharField(max_length=64, unique=True)
    from_account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="sent_invites")
    to_phone = models.CharField(max_length=20, db_index=True)
    relationship = models.CharField(max_length=40, blank=True, default="")
    status = models.CharField(max_length=10, choices=InviteStatus.choices, default=InviteStatus.PENDING)
    family = models.ForeignKey(Family, null=True, blank=True, on_delete=models.SET_NULL, related_name="invites")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    responded_at = models.DateTimeField(null=True, blank=True)

    @property
    def is_open(self):
        return self.status == InviteStatus.PENDING and self.expires_at > timezone.now()


class Platform(models.TextChoices):
    ANDROID = "ANDROID", "Android"
    IOS = "IOS", "iOS"


class Device(models.Model):
    """A phone a member shares from, with its latest reported state."""

    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="devices")
    install_id = models.CharField(max_length=64)
    name = models.CharField(max_length=100, blank=True, default="")
    platform = models.CharField(max_length=10, choices=Platform.choices, default=Platform.ANDROID)
    enabled = models.BooleanField(default=True, help_text="Admin can hide a device from the family map")
    battery = models.PositiveSmallIntegerField(null=True, blank=True)
    charging = models.BooleanField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_latitude = models.FloatField(null=True, blank=True)
    last_longitude = models.FloatField(null=True, blank=True)
    last_accuracy = models.FloatField(null=True, blank=True)
    last_recorded_at = models.DateTimeField(null=True, blank=True)
    # Bus the member is on (from the live feed), e.g. {"route_number": "6A", "next_stop": "...", "eta": "..."}
    bus = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["account", "install_id"], name="unique_device_install")]

    def __str__(self):
        return f"{self.name or self.install_id} ({self.account})"


class ShareMode(models.TextChoices):
    TRIP = "TRIP", "This trip"
    TIMED = "TIMED", "For a while"
    ALWAYS = "ALWAYS", "Always"


class ShareSession(models.Model):
    """The member's own decision to share. No active session -> no location is stored or shown."""

    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="share_sessions")
    mode = models.CharField(max_length=10, choices=ShareMode.choices)
    started_at = models.DateTimeField(auto_now_add=True)
    ends_at = models.DateTimeField(null=True, blank=True)
    stopped_at = models.DateTimeField(null=True, blank=True)
    # TRIP mode: {"vehicle_id", "route_number", "stop_id", "stop_name"}
    trip = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]

    def is_active(self, now=None):
        now = now or timezone.now()
        return self.stopped_at is None and (self.ends_at is None or self.ends_at > now)


class LocationPing(models.Model):
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="pings")
    latitude = models.FloatField()
    longitude = models.FloatField()
    accuracy = models.FloatField(null=True, blank=True)
    battery = models.PositiveSmallIntegerField(null=True, blank=True)
    charging = models.BooleanField(null=True, blank=True)
    bus = models.JSONField(null=True, blank=True)
    recorded_at = models.DateTimeField(db_index=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["recorded_at"]
        indexes = [models.Index(fields=["device", "recorded_at"], name="ping_device_time_idx")]
