from django.core.management.base import BaseCommand

from automation.crypto import decrypt_stream


class Command(BaseCommand):
    help = ("Decrypt a backup or archived photo downloaded from Drive. A full backup becomes a .tar.gz "
            "holding database.json.gz (load with `loaddata`) and media/ (copy into MEDIA_ROOT).")

    def add_arguments(self, parser):
        parser.add_argument("source")
        parser.add_argument("dest")

    def handle(self, *args, **opts):
        with open(opts["source"], "rb") as src, open(opts["dest"], "wb") as dst:
            decrypt_stream(src, dst)
        self.stdout.write(self.style.SUCCESS(f"Written {opts['dest']}"))
