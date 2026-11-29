from django.contrib import admin

from apps.devices.models import AppRelease, DeviceToken


@admin.register(AppRelease)
class AppReleaseAdmin(admin.ModelAdmin):
    list_display = ("platform", "version_name", "version_code", "min_supported_code", "is_active", "created_at")
    list_filter = ("platform", "is_active")


@admin.register(DeviceToken)
class DeviceTokenAdmin(admin.ModelAdmin):
    list_display = ("short_token", "platform", "app_version", "device_model", "is_active", "last_seen_at")
    list_filter = ("platform", "is_active", "app_version")
    search_fields = ("token", "device_model")
    readonly_fields = ("created_at", "last_seen_at")

    @admin.display(description="Token")
    def short_token(self, obj):
        return f"…{obj.token[-12:]}"
