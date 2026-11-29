"""In-app update check and push-token registration."""
from rest_framework import status
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from apps.devices.models import AppRelease, DeviceToken
from apps.devices.serializers import DeviceRegisterSerializer, DeviceUnregisterSerializer, VersionQuerySerializer


class DeviceRegisterThrottle(AnonRateThrottle):
    scope = "device_register"
    rate = "20/hour"


class AppVersionView(APIView):
    """
    GET /api/app/version/?platform=android&version_code=10000

    The newest active release, and whether this build should (or must) update.
    """

    def get(self, request):
        params = VersionQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        platform = params.validated_data["platform"]
        current = params.validated_data.get("version_code")
        release = AppRelease.objects.filter(platform=platform, is_active=True).order_by("-version_code").first()
        if release is None:
            return Response({"result": None})
        update_available = current is not None and current < release.version_code
        return Response({
            "result": {
                "platform": release.platform,
                "latest_version_name": release.version_name,
                "latest_version_code": release.version_code,
                "min_supported_code": release.min_supported_code,
                "download_url": release.download_url,
                "release_notes": release.release_notes,
                "update_available": update_available,
                "force_update": current is not None and current < release.min_supported_code,
            }
        })


class DeviceRegisterView(APIView):
    """
    POST /api/devices/register/  {token, platform, app_version, app_version_code, os_version, device_model}

    Stores (or refreshes) a push token. Idempotent: the same token updates one row.
    """

    throttle_classes = [DeviceRegisterThrottle]

    def post(self, request):
        serializer = DeviceRegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        device, created = serializer.save()
        return Response(
            {"result": {"registered": True, "platform": device.platform}},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class DeviceUnregisterView(APIView):
    """POST /api/devices/unregister/ {token} — stop sending to this install (e.g. notifications turned off)."""

    throttle_classes = [DeviceRegisterThrottle]

    def post(self, request):
        serializer = DeviceUnregisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        DeviceToken.objects.filter(token=serializer.validated_data["token"]).update(is_active=False)
        return Response({"result": {"registered": False}})
