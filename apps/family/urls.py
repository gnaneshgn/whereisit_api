from django.urls import path

from apps.family import views

app_name = "family"

urlpatterns = [
    # Auth (TrackMate dashboard + VizagMove)
    path("auth/phone", views.PhoneLoginView.as_view(), name="auth-phone"),
    path("auth/refresh", views.RefreshView.as_view(), name="auth-refresh"),
    path("auth/logout", views.LogoutView.as_view(), name="auth-logout"),
    path("auth/me", views.MeView.as_view(), name="auth-me"),
    # Rider (VizagMove)
    path("share/status", views.ShareStatusView.as_view(), name="share-status"),
    path("share/start", views.ShareStartView.as_view(), name="share-start"),
    path("share/stop", views.ShareStopView.as_view(), name="share-stop"),
    path("share/invites", views.InviteCreateView.as_view(), name="share-invites"),
    path("share/families/<int:membership_id>", views.LeaveFamilyView.as_view(), name="share-leave"),
    path("locations", views.LocationUploadView.as_view(), name="locations"),
    # Invite links (family member)
    path("invites/<str:token>", views.InviteDetailView.as_view(), name="invite-detail"),
    path("invites/<str:token>/accept", views.InviteAcceptView.as_view(), name="invite-accept"),
    path("invites/<str:token>/decline", views.InviteDeclineView.as_view(), name="invite-decline"),
    # Families
    path("families", views.FamilyView.as_view(), name="families"),
    path("families/mine", views.FamilyView.as_view(), name="family-mine"),
    path("families/mine/regenerate-code", views.RegenerateCodeView.as_view(), name="family-regenerate"),
    path("families/join", views.JoinFamilyView.as_view(), name="family-join"),
    # Dashboard (family admin)
    path("admin/map", views.AdminMapView.as_view(), name="admin-map"),
    path("admin/requests", views.AdminRequestsView.as_view(), name="admin-requests"),
    path("admin/requests/<int:membership_id>/<str:action>", views.AdminRequestActionView.as_view(),
         name="admin-request-action"),
    path("admin/users", views.AdminUsersView.as_view(), name="admin-users"),
    path("admin/users/<int:account_id>", views.AdminUserDetailView.as_view(), name="admin-user"),
    path("admin/devices", views.AdminDevicesView.as_view(), name="admin-devices"),
    path("admin/devices/<int:device_id>", views.AdminDeviceDetailView.as_view(), name="admin-device"),
    path("admin/devices/<int:device_id>/locations", views.AdminDeviceLocationsView.as_view(),
         name="admin-device-locations"),
    path("admin/devices/<int:device_id>/<str:action>", views.AdminDeviceToggleView.as_view(),
         name="admin-device-toggle"),
]
