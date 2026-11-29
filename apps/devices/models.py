from django.db import models


class Platform(models.TextChoices):
    ANDROID = "android", "Android"
    IOS = "ios", "iOS"


class AppRelease(models.Model):
    """
    A published app build. The newest active release per platform is what the
    in-app update check offers; ``min_supported_code`` forces older builds to update.
    Manage these in Django admin when you share a new APK.
    """

    platform = models.CharField(max_length=10, choices=Platform.choices, default=Platform.ANDROID, db_index=True)
    version_name = models.CharField(max_length=32, help_text="Shown to users, e.g. 1.2.0")
    version_code = models.PositiveIntegerField(help_text="Integer build number; higher = newer (1.2.0 -> 10200)")
    min_supported_code = models.PositiveIntegerField(
        default=0, help_text="Builds below this code must update (forced). 0 = never force."
    )
    download_url = models.URLField(max_length=500, help_text="Where the APK / store page is")
    release_notes = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True, help_text="Untick to withdraw a release")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["platform", "-version_code"]
        constraints = [
            models.UniqueConstraint(fields=["platform", "version_code"], name="unique_release_per_platform"),
        ]

    def __str__(self):
        return f"{self.get_platform_display()} {self.version_name} ({self.version_code})"


class DeviceToken(models.Model):
    """A push notification token (FCM) for one app install."""

    token = models.CharField(max_length=512, unique=True)
    platform = models.CharField(max_length=10, choices=Platform.choices, default=Platform.ANDROID, db_index=True)
    app_version = models.CharField(max_length=32, blank=True, default="")
    app_version_code = models.PositiveIntegerField(null=True, blank=True)
    os_version = models.CharField(max_length=32, blank=True, default="")
    device_model = models.CharField(max_length=100, blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ["-last_seen_at"]

    def __str__(self):
        return f"{self.get_platform_display()} …{self.token[-10:]}"
