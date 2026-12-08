"""Clinic expenses: what was paid, how, and the bills behind it.

Kept apart from the daily entry: an expense can be added at any time, for
today or an earlier date, without the day's collection being submitted."""
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class Mode(models.TextChoices):
    BANK = "bank", "Bank transfer"
    UPI = "upi", "UPI"
    CASH = "cash", "Cash"
    PERSONAL = "personal", "Personal account"


class Expense(models.Model):
    clinic = models.ForeignKey("records.Clinic", on_delete=models.PROTECT, related_name="expenses")
    date = models.DateField(db_index=True, help_text="The day the money was paid.")
    details = models.CharField("Expense details", max_length=300)
    amount_paise = models.BigIntegerField()
    mode = models.CharField("Paid by", max_length=10, choices=Mode.choices)
    paid_from = models.CharField(
        "Whose account", max_length=120, blank=True,
        help_text="Only for 'Personal account': whose account the money came from.",
    )
    added_on = models.DateField(db_index=True, help_text="The day it was added to the app (India time).")
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    submitted_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(null=True, blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")

    class Meta:
        ordering = ["-date", "clinic__name", "submitted_at", "id"]

    def __str__(self):
        return f"{self.clinic.name}, {self.date:%d %b %Y}: {self.details}"

    @property
    def is_backdated(self):
        return self.added_on > self.date

    @property
    def paid_by_label(self):
        label = self.get_mode_display()
        if self.mode == Mode.PERSONAL and self.paid_from:
            label += f" ({self.paid_from})"
        return label

    def snapshot(self):
        return {
            "clinic": self.clinic.name,
            "date": self.date.isoformat(),
            "details": self.details,
            "amount": self.amount_paise / 100,
            "paid_by": self.get_mode_display(),
            "paid_from": self.paid_from,
            "bills": [f.original_name for f in self.files.all()],
        }


def expense_file_path(instance, filename):
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
    today = timezone.localdate()
    return f"expenses/{today:%Y/%m}/{uuid.uuid4().hex}.{ext}"


class ExpenseFile(models.Model):
    """A bill, invoice or payment screenshot for one expense. Archived to
    Drive and removed from the server after the same period as entry photos."""

    expense = models.ForeignKey(Expense, on_delete=models.CASCADE, related_name="files")
    file = models.FileField(upload_to=expense_file_path, max_length=255, blank=True)
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100)
    size = models.PositiveIntegerField(default=0)
    sha256 = models.CharField(max_length=64, db_index=True)
    uploaded_at = models.DateTimeField(default=timezone.now)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    archived_at = models.DateTimeField(null=True, blank=True, help_text="Copied to the Drive archive.")
    archive_ref = models.CharField(max_length=200, blank=True)
    removed_from_server_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.original_name

    @property
    def is_image(self):
        return self.content_type.startswith("image/")

    @property
    def extension(self):
        return "pdf" if self.content_type == "application/pdf" else "jpg"
