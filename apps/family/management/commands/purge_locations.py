from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.family.models import LocationPing


class Command(BaseCommand):
    help = "Delete family location history older than TRACKMATE.LOCATION_RETENTION_HOURS (default 24 h)."

    def handle(self, *args, **options):
        hours = settings.TRACKMATE["LOCATION_RETENTION_HOURS"]
        deleted, _ = LocationPing.objects.filter(recorded_at__lt=timezone.now() - timedelta(hours=hours)).delete()
        self.stdout.write(f"Deleted {deleted} location points older than {hours} h.")
