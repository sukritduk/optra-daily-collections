import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class Clinic(models.Model):
    name = models.CharField(max_length=120, unique=True)
    has_roster = models.BooleanField(
        default=True, help_text="Show therapist session rows on the daily entry form."
    )
    cap_30 = models.PositiveSmallIntegerField("Daily cap, 30 min", default=16)
    cap_60 = models.PositiveSmallIntegerField("Daily cap, 60 min", default=8)
    cap_home = models.PositiveSmallIntegerField(
        "Daily cap, home visit", null=True, blank=True, default=5, help_text="Leave blank for no cap."
    )
    cap_group = models.PositiveSmallIntegerField("Daily cap, group", default=4)
    active = models.BooleanField(default=True)
    expenses_enabled = models.BooleanField(
        "Expense tracker on", default=False,
        help_text="Let staff of this clinic add daily expenses and bills.",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def active_methods(self):
        return self.payment_methods.filter(active=True)

    def active_attachment_types(self):
        return self.attachment_types.filter(active=True)

    def roster_on(self, day):
        return Therapist.objects.active_on(day).filter(clinics=self)


class PaymentMethod(models.Model):
    class Kind(models.TextChoices):
        CASH = "cash", "Cash"
        UPI = "upi", "UPI"
        CARD = "card", "Card / PoS"
        OTHER = "other", "Other"

    clinic = models.ForeignKey(Clinic, on_delete=models.CASCADE, related_name="payment_methods")
    name = models.CharField(max_length=80, help_text="e.g. UPI (BharatPe)")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    order = models.PositiveSmallIntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["clinic", "order", "id"]
        unique_together = [("clinic", "name")]

    def __str__(self):
        return f"{self.clinic.name}: {self.name}"


class AttachmentType(models.Model):
    clinic = models.ForeignKey(Clinic, on_delete=models.CASCADE, related_name="attachment_types")
    name = models.CharField(max_length=120, help_text="e.g. BharatPe UPI day-total screenshot")
    required = models.BooleanField(default=True)
    payment_method = models.ForeignKey(
        "PaymentMethod", on_delete=models.SET_NULL, null=True, blank=True, related_name="attachment_types",
        help_text="If set, this file is only needed on days when this payment method has money in it.",
    )
    only_on_busy_days = models.BooleanField(
        "Only on days with a collection or session", default=False,
        help_text="Tick to skip this file on a day with no money collected and no sessions.",
    )
    order = models.PositiveSmallIntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["clinic", "order", "id"]
        unique_together = [("clinic", "name")]

    def clean(self):
        super().clean()
        if self.payment_method_id and self.clinic_id and self.payment_method.clinic_id != self.clinic_id:
            from django.core.exceptions import ValidationError
            raise ValidationError({"payment_method": "Choose a payment method of this same clinic."})

    def needed_for(self, payments, sessions=0):
        """Is this file required, given {PaymentMethod: paise} and the session total for the day?"""
        if not self.required:
            return False
        if self.only_on_busy_days and sessions <= 0 and not any(p > 0 for p in payments.values()):
            return False
        if self.payment_method_id is None:
            return True
        return any(m.id == self.payment_method_id and paise > 0 for m, paise in payments.items())

    def __str__(self):
        return f"{self.clinic.name}: {self.name}"


class TherapistQuerySet(models.QuerySet):
    def active_on(self, day):
        return self.filter(active_from__lte=day).filter(
            models.Q(active_to__isnull=True) | models.Q(active_to__gte=day)
        )


class Therapist(models.Model):
    name = models.CharField(max_length=120)
    clinics = models.ManyToManyField(Clinic, related_name="therapists")
    active_from = models.DateField(default=timezone.localdate)
    active_to = models.DateField(
        null=True, blank=True, help_text="Set this to remove the therapist from the form. Past records stay."
    )
    sort_order = models.PositiveIntegerField(
        default=0, help_text="Position on the dashboard, entry form and reports (smallest first)."
    )

    objects = TherapistQuerySet.as_manager()

    class Meta:
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name

    @property
    def is_current(self):
        today = timezone.localdate()
        return self.active_from <= today and (self.active_to is None or self.active_to >= today)


class DailyEntry(models.Model):
    clinic = models.ForeignKey(Clinic, on_delete=models.PROTECT, related_name="entries")
    date = models.DateField(db_index=True)
    note = models.TextField(blank=True)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="entries_submitted"
    )
    submitted_at = models.DateTimeField(default=timezone.now)
    is_late = models.BooleanField(default=False, help_text="Submitted after the day it covers.")
    has_duplicate_file = models.BooleanField(default=False)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    updated_at = models.DateTimeField(null=True, blank=True)
    checked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    checked_at = models.DateTimeField(null=True, blank=True)
    checked_note = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["-date", "clinic__name"]
        constraints = [
            models.UniqueConstraint(fields=["clinic", "date"], name="one_entry_per_clinic_per_day")
        ]
        verbose_name_plural = "daily entries"

    def __str__(self):
        return f"{self.clinic.name} {self.date:%d %b %Y}"

    @property
    def total_paise(self):
        return sum(p.amount_paise for p in self.payments.all())

    @property
    def total_sessions(self):
        return sum(r.total for r in self.sessions.all())

    def snapshot(self):
        """Plain dict of everything in the entry, for the audit log."""
        return {
            "clinic": self.clinic.name,
            "date": self.date.isoformat(),
            "note": self.note,
            "payments": {p.method.name: p.amount_paise for p in self.payments.select_related("method")},
            "sessions": {
                r.therapist.name: {
                    "30": r.s30, "60": r.s60, "home": r.home, "group": r.group,
                    "new_patients": r.new_patients, "status": r.status,
                }
                for r in self.sessions.select_related("therapist")
            },
            "attachments": [
                {"type": a.type.name, "file": a.original_name, "sha256": a.sha256}
                for a in self.attachments.select_related("type")
            ],
        }


class EntryPayment(models.Model):
    entry = models.ForeignKey(DailyEntry, on_delete=models.CASCADE, related_name="payments")
    method = models.ForeignKey(PaymentMethod, on_delete=models.PROTECT)
    amount_paise = models.BigIntegerField(default=0)

    class Meta:
        unique_together = [("entry", "method")]
        ordering = ["method__order", "method_id"]

    @property
    def rupees(self):
        return self.amount_paise / 100


class DayStatus(models.TextChoices):
    PRESENT = "present", "Present"
    HALF_DAY = "half_day", "Half-day leave"
    NO_PATIENTS = "no_patients", "Present, no patients"
    LEAVE = "leave", "Leave"
    WEEK_OFF = "week_off", "Week-off"
    NCNS = "ncns", "NCNS (no call, no show)"


ZERO_DAY_STATUSES = [DayStatus.NO_PATIENTS, DayStatus.LEAVE, DayStatus.WEEK_OFF, DayStatus.NCNS]


class SessionRow(models.Model):
    entry = models.ForeignKey(DailyEntry, on_delete=models.CASCADE, related_name="sessions")
    therapist = models.ForeignKey(Therapist, on_delete=models.PROTECT, related_name="session_rows")
    s30 = models.PositiveSmallIntegerField("30 min", default=0)
    s60 = models.PositiveSmallIntegerField("60 min", default=0)
    home = models.PositiveSmallIntegerField("Home visit", default=0)
    group = models.PositiveSmallIntegerField("Group", default=0)
    new_patients = models.PositiveSmallIntegerField(
        "New patients assigned", default=0, help_text="Not a session: not counted in the total."
    )
    status = models.CharField(max_length=20, choices=DayStatus.choices, default=DayStatus.PRESENT)
    from_therapist = models.BooleanField(
        default=False, help_text="Filled in by the therapist from their own login, not by reception."
    )

    class Meta:
        unique_together = [("entry", "therapist")]
        ordering = ["therapist__sort_order", "therapist__name"]

    @property
    def total(self):
        return self.s30 + self.s60 + self.home + self.group


# What a therapist may choose for their own day (NCNS is reception's call).
THERAPIST_STATUSES = [DayStatus.PRESENT, DayStatus.HALF_DAY, DayStatus.LEAVE, DayStatus.WEEK_OFF, DayStatus.NO_PATIENTS]


class TherapistDay(models.Model):
    """A therapist's own report of their day, sent from their login.

    It can arrive before reception submits the clinic's daily entry. When the
    entry is saved, these values are copied into its session rows and
    reception cannot change them (only an admin can).
    """

    therapist = models.ForeignKey(Therapist, on_delete=models.PROTECT, related_name="own_days")
    clinic = models.ForeignKey(Clinic, on_delete=models.PROTECT, related_name="therapist_days")
    date = models.DateField(db_index=True)
    s30 = models.PositiveSmallIntegerField("30 min", default=0)
    s60 = models.PositiveSmallIntegerField("60 min", default=0)
    home = models.PositiveSmallIntegerField("Home visit", default=0)
    group = models.PositiveSmallIntegerField("Group", default=0)
    new_patients = models.PositiveSmallIntegerField("New patients assigned", default=0)
    status = models.CharField(max_length=20, choices=DayStatus.choices, default=DayStatus.PRESENT)
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    submitted_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-date", "therapist__sort_order"]
        constraints = [
            # A therapist on two clinics sends one report for each clinic.
            models.UniqueConstraint(fields=["therapist", "clinic", "date"], name="one_report_per_therapist_clinic_day")
        ]

    def __str__(self):
        return f"{self.therapist.name} {self.date:%d %b %Y}"

    @property
    def total(self):
        return self.s30 + self.s60 + self.home + self.group

    def counts(self):
        return {k: getattr(self, k) for k in ("s30", "s60", "home", "group", "new_patients")}


def attachment_path(instance, filename):
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
    today = timezone.localdate()
    return f"attachments/{today:%Y/%m}/{uuid.uuid4().hex}.{ext}"


class Attachment(models.Model):
    entry = models.ForeignKey(DailyEntry, on_delete=models.CASCADE, related_name="attachments")
    type = models.ForeignKey(AttachmentType, on_delete=models.PROTECT)
    file = models.FileField(upload_to=attachment_path, max_length=255, blank=True)
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100)
    size = models.PositiveIntegerField(default=0)
    sha256 = models.CharField(max_length=64, db_index=True, help_text="Fingerprint of the file as uploaded.")
    uploaded_at = models.DateTimeField(default=timezone.now)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    duplicate_of = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL)
    archived_at = models.DateTimeField(null=True, blank=True, help_text="Copied to the Drive archive.")
    archive_ref = models.CharField(max_length=200, blank=True)
    removed_from_server_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["type__order", "id"]

    def __str__(self):
        return f"{self.type.name} ({self.original_name})"

    @property
    def is_image(self):
        return self.content_type.startswith("image/")
