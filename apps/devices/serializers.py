from rest_framework import serializers

from apps.devices.models import DeviceToken, Platform

# FCM / APNs tokens: URL-safe base64-ish with ':' separators. Reject anything else.
TOKEN_PATTERN = r"^[A-Za-z0-9_:\-\.]+$"


class VersionQuerySerializer(serializers.Serializer):
    platform = serializers.ChoiceField(choices=Platform.choices, default=Platform.ANDROID)
    version_code = serializers.IntegerField(min_value=0, required=False)


class DeviceRegisterSerializer(serializers.Serializer):
    token = serializers.RegexField(TOKEN_PATTERN, min_length=20, max_length=512)
    platform = serializers.ChoiceField(choices=Platform.choices, default=Platform.ANDROID)
    app_version = serializers.CharField(max_length=32, required=False, allow_blank=True, default="")
    app_version_code = serializers.IntegerField(min_value=0, required=False, allow_null=True, default=None)
    os_version = serializers.CharField(max_length=32, required=False, allow_blank=True, default="")
    device_model = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")

    def save(self):
        data = dict(self.validated_data)
        token = data.pop("token")
        device, created = DeviceToken.objects.update_or_create(token=token, defaults={**data, "is_active": True})
        return device, created


class DeviceUnregisterSerializer(serializers.Serializer):
    token = serializers.RegexField(TOKEN_PATTERN, min_length=20, max_length=512)
