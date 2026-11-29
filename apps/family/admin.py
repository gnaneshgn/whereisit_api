from django.contrib import admin

from apps.family.models import Account, Device, Family, Membership, ShareInvite, ShareSession


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ("phone", "name", "created_at", "last_login_at")
    search_fields = ("phone", "name")


class MembershipInline(admin.TabularInline):
    model = Membership
    extra = 0
    raw_id_fields = ("account",)


@admin.register(Family)
class FamilyAdmin(admin.ModelAdmin):
    list_display = ("name", "admin", "join_code", "created_at")
    search_fields = ("name", "join_code", "admin__phone")
    inlines = [MembershipInline]


@admin.register(ShareInvite)
class ShareInviteAdmin(admin.ModelAdmin):
    list_display = ("from_account", "to_phone", "relationship", "status", "created_at", "expires_at")
    list_filter = ("status",)
    exclude = ("token",)  # the token is a secret link


@admin.register(ShareSession)
class ShareSessionAdmin(admin.ModelAdmin):
    list_display = ("account", "mode", "started_at", "ends_at", "stopped_at")
    list_filter = ("mode",)


@admin.register(Device)
class DeviceAdmin(admin.ModelAdmin):
    # Positions are deliberately not listed: they're for the family, not site staff
    list_display = ("account", "name", "platform", "enabled", "battery", "last_seen_at")
    list_filter = ("platform", "enabled")
    exclude = ("last_latitude", "last_longitude", "last_accuracy", "bus")
