from cryptography.fernet import Fernet
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Print a new encryption key for FIELD_ENCRYPTION_KEY or BACKUP_ENCRYPTION_KEY."

    def handle(self, *args, **opts):
        self.stdout.write(Fernet.generate_key().decode())
