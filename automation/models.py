import secrets

from django.conf import settings
from django.db import models
from django.utils import timezone

from .crypto import decrypt_text, encrypt_text


class SystemSettings(models.Model):
    """One row of settings the super admin controls from the System page."""

    telegram_token_enc = models.TextField(blank=True)
    telegram_bot_username = models.CharField(max_length=100, blank=True)
    telegram_last_update_id = models.BigIntegerField(default=0)
    summary_hour = models.PositiveSmallIntegerField(default=21)
    summary_minute = models.PositiveSmallIntegerField(default=30)

    drive_client_id = models.CharField(max_length=200, blank=True)
    drive_client_secret_enc = models.TextField(blank=True)
    drive_refresh_token_enc = models.TextField(blank=True)
    drive_account_email = models.CharField(max_length=200, blank=True)
    drive_root_folder_id = models.CharField(max_length=200, blank=True)
    drive_backup_folder_id = models.CharField(max_length=200, blank=True)
    drive_db_folder_id = models.CharField(max_length=200, blank=True)
    drive_archive_folder_id = models.CharField(max_length=200, blank=True)

    photo_retention_days = models.PositiveSmallIntegerField(default=90)
    full_backup_every_days = models.PositiveSmallIntegerField(default=15)
    nightly_db_keep = models.PositiveSmallIntegerField(default=7)

    class Meta:
        verbose_name_plural = "system settings"

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    # encrypted fields
    @property
    def telegram_token(self):
        return decrypt_text(self.telegram_token_enc)

    @telegram_token.setter
    def telegram_token(self, value):
        self.telegram_token_enc = encrypt_text(value)

    @property
    def drive_client_secret(self):
        return decrypt_text(self.drive_client_secret_enc)

    @drive_client_secret.setter
    def drive_client_secret(self, value):
        self.drive_client_secret_enc = encrypt_text(value)

    @property
    def drive_refresh_token(self):
        return decrypt_text(self.drive_refresh_token_enc)

    @drive_refresh_token.setter
    def drive_refresh_token(self, value):
        self.drive_refresh_token_enc = encrypt_text(value)

    @property
    def drive_connected(self):
        return bool(self.drive_refresh_token_enc and self.drive_client_id)

    @property
    def telegram_ready(self):
        return bool(self.telegram_token_enc)


class TelegramLink(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="telegram")
    chat_id = models.CharField(max_length=50, blank=True)
    link_code = models.CharField(max_length=20, blank=True)
    code_created_at = models.DateTimeField(null=True, blank=True)
    linked_at = models.DateTimeField(null=True, blank=True)

    def new_code(self):
        self.link_code = secrets.token_hex(4)
        self.code_created_at = timezone.now()
        self.save()
        return self.link_code

    @property
    def is_linked(self):
        return bool(self.chat_id)


class SummaryLog(models.Model):
    """One row per day: did the 9:30 PM summary go out?"""

    date = models.DateField(unique=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    correction_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-date"]


class BackupLog(models.Model):
    class Kind(models.TextChoices):
        FULL = "full", "Full backup"
        DB = "db", "Nightly database copy"
        ARCHIVE = "archive", "Photo archive"
        CLEANUP = "cleanup", "Photo cleanup"

    kind = models.CharField(max_length=10, choices=Kind.choices)
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    ok = models.BooleanField(default=False)
    size = models.BigIntegerField(default=0)
    remote_name = models.CharField(max_length=200, blank=True)
    remote_id = models.CharField(max_length=200, blank=True)
    detail = models.TextField(blank=True)

    class Meta:
        ordering = ["-started_at"]

    def __str__(self):
        return f"{self.get_kind_display()} {self.started_at:%Y-%m-%d %H:%M} {'OK' if self.ok else 'FAILED'}"
