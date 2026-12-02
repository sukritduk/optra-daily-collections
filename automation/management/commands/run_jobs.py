from django.core.management.base import BaseCommand

from automation.jobs import run_due


class Command(BaseCommand):
    help = "Run whatever is due: Telegram summary, corrections, photo archive, backups, cleanup. Schedule hourly."

    def handle(self, *args, **opts):
        run_due(out=self.stdout.write)
