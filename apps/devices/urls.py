from django.urls import path

from apps.devices import views

app_name = "devices"

urlpatterns = [
    path("app/version/", views.AppVersionView.as_view(), name="app-version"),
    path("devices/register/", views.DeviceRegisterView.as_view(), name="device-register"),
    path("devices/unregister/", views.DeviceUnregisterView.as_view(), name="device-unregister"),
]
