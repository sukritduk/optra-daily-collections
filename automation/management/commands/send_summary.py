from datetime import datetime

from django.core.management.base import BaseCommand
from django.utils import timezone

from automation.jobs import send_summary
from automation.summary import build_summary
from records.models import Clinic


class Command(BaseCommand):
    help = "Print or send the daily summary for a date (default today)."

    def add_arguments(self, parser):
        parser.add_argument("--date", help="YYYY-MM-DD")
        parser.add_argument("--send", action="store_true", help="Send it now, even if already sent.")

    def handle(self, *args, **opts):
        day = datetime.strptime(opts["date"], "%Y-%m-%d").date() if opts["date"] else timezone.localdate()
        if opts["send"]:
            sent, err = send_summary(day, force=True)
            self.stdout.write(f"sent to {sent}" + (f"; problems: {err}" if err else ""))
        else:
            self.stdout.write(build_summary(day, Clinic.objects.filter(active=True).order_by("name"), corporate=True))
