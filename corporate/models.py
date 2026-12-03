"""Corporate visits: visiting physios log what they did at a corporate office.

No money and no therapy sessions here. Each corporate has its own list of log
fields (counts or free text), a weekly visit roster and the physios assigned
to it. On roster days the assigned physios get the corporate's boxes on their
own "My day" page.
"""
from django.conf import settings
from django.db import models
from django.utils import timezone

WEEKDAYS = [(0, "Mon"), (1, "Tue"), (2, "Wed"), (3, "Thu"), (4, "Fri"), (5, "Sat"), (6, "Sun")]
WEEKDAY_NAMES = dict(WEEKDAYS)

# The fields from the first real log Sukrit shared (Dec 2026). New corporates
# start with these; each corporate can change its own list.
DEFAULT_FIELDS = [
    ("New request", "number"),
    ("Scheduled", "number"),
    ("Floor assessment", "number"),
    ("Physio assessment", "number"),
    ("Physio consultation", "number"),
    ("Floor visit", "text"),
    ("Floor ergo talk", "number"),
]


class Corporate(models.Model):
    name = models.CharField(max_length=120, unique=True)
    visit_days = models.CharField(
        max_length=7, blank=True, default="",
        help_text="Weekdays with a visit, as digits: 0 = Monday … 6 = Sunday.",
    )
    physios = models.ManyToManyField("records.Therapist", blank=True, related_name="corporates")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def weekday_list(self):
        return sorted({int(c) for c in self.visit_days if c.isdigit() and int(c) < 7})

    def visits_on(self, day):
        return day.weekday() in self.weekday_list

    @property
    def roster_label(self):
        days = self.weekday_list
        if not days:
            return "No fixed days"
        if days == list(range(7)):
            return "Every day"
        return ", ".join(WEEKDAY_NAMES[d] for d in days)

    def active_fields(self):
        return self.fields.filter(active=True)

    def current_physios(self, day=None):
        from records.models import Therapist
        day = day or timezone.localdate()
        return Therapist.objects.active_on(day).filter(corporates=self)

    def add_default_fields(self):
        for n, (label, kind) in enumerate(DEFAULT_FIELDS):
            CorporateField.objects.get_or_create(corporate=self, label=label,
                                                 defaults={"kind": kind, "order": (n + 1) * 10})


class CorporateField(models.Model):
    class Kind(models.TextChoices):
        NUMBER = "number", "Number"
        TEXT = "text", "Text"

    corporate = models.ForeignKey(Corporate, on_delete=models.CASCADE, related_name="fields")
    label = models.CharField(max_length=80)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.NUMBER)
    order = models.PositiveSmallIntegerField(default=0)
    active = models.BooleanField(default=True, help_text="Removed fields stay on past logs.")

    class Meta:
        ordering = ["corporate", "order", "id"]
        unique_together = [("corporate", "label")]

    def __str__(self):
        return f"{self.corporate.name}: {self.label}"


class CorporateLog(models.Model):
    """One physio's log for one corporate visit day."""

    corporate = models.ForeignKey(Corporate, on_delete=models.CASCADE, related_name="logs")
    therapist = models.ForeignKey("records.Therapist", on_delete=models.PROTECT, related_name="corporate_logs")
    date = models.DateField(db_index=True)
    visited = models.BooleanField(default=True)
    # {"<field id>": {"label": "New request", "kind": "number", "value": 3}}
    # The label is copied in so old logs still read right after a rename.
    values = models.JSONField(default=dict, blank=True)
    note = models.TextField(blank=True)
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    submitted_at = models.DateTimeField(default=timezone.now)
    from_physio = models.BooleanField(default=True, help_text="Sent by the physio from their own login.")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    updated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-date", "corporate__name", "therapist__sort_order", "therapist__name"]
        constraints = [
            models.UniqueConstraint(fields=["corporate", "therapist", "date"], name="one_corporate_log_per_physio_per_day")
        ]

    def __str__(self):
        return f"{self.corporate.name} {self.date:%d %b %Y} ({self.therapist.name})"

    def value_for(self, field):
        v = self.values.get(str(field.id))
        return None if v is None else v.get("value")

    def lines(self):
        """[(label, value)] in the order the values were saved."""
        out = []
        for item in self.values.values():
            v = item.get("value")
            if v in (None, ""):
                v = 0 if item.get("kind") == "number" else ""
            out.append((item.get("label", "?"), v))
        return out

    def snapshot(self):
        return {"corporate": self.corporate.name, "physio": self.therapist.name, "date": self.date.isoformat(),
                "visited": self.visited, "values": {k: v for k, v in self.lines()}, "note": self.note}
