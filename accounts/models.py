from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class Role(models.TextChoices):
    USER = "user", "User (receptionist)"
    THERAPIST = "therapist", "Therapist"
    ADMIN = "admin", "Admin"
    SUPERADMIN = "superadmin", "Super admin"


# Feature switches. The role sets the defaults; the super admin can switch
# individual features on or off per account.
FEATURES = {
    "submit_entry": "Submit daily entry",
    "view_dashboard": "View clinic dashboard",
    "history_any_range": "View entries for any date range",
    "backdate_any": "Submit entries for any past date",
    "edit_entries": "Edit or delete submitted entries",
    "mark_checked": "Mark an entry as checked",
    "export": "Download Excel / CSV",
    "manage_therapists": "Manage therapists",
    "reports": "Therapist and leave reports",
    "manage_users": "Create users and assign access",
    "reset_two_step": "Reset someone's two-step login",
    "system_settings": "Telegram summary and backup settings",
    "audit_log": "View audit log",
    "corporate_logs": "View corporate logs",
    "manage_corporates": "Manage corporates, their physios and logs",
    "therapist_self": "Therapist page: own sessions and leave",
    "submit_expense": "Add clinic expenses",
    "view_expenses": "See all expenses, their bills and the expense downloads",
    "edit_expenses": "Edit or delete expenses",
}

ROLE_DEFAULTS = {
    Role.USER: {"submit_entry", "view_dashboard", "submit_expense"},
    Role.ADMIN: {
        "submit_entry", "view_dashboard", "history_any_range", "backdate_any",
        "edit_entries", "mark_checked", "export", "manage_therapists", "reports",
        "manage_users",  # receptionists at their own clinics only
        "corporate_logs", "manage_corporates",
        "submit_expense", "view_expenses", "edit_expenses",
    },
    Role.THERAPIST: {"therapist_self"},
    Role.SUPERADMIN: set(FEATURES) - {"therapist_self"},
}

# Features only the super admin can ever have, whatever the switches say.
SUPERADMIN_ONLY = {"reset_two_step", "system_settings", "audit_log"}


class User(AbstractUser):
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.USER)
    clinics = models.ManyToManyField("records.Clinic", blank=True, related_name="staff")
    # {"export": true, "edit_entries": false} overrides the role defaults.
    feature_overrides = models.JSONField(default=dict, blank=True)
    failed_logins = models.PositiveSmallIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    must_change_password = models.BooleanField(default=False)
    therapist = models.OneToOneField(
        "records.Therapist", null=True, blank=True, on_delete=models.SET_NULL, related_name="login",
        help_text="For a therapist login: whose sessions and leave this person reports.",
    )

    class Meta:
        ordering = ["username"]

    def __str__(self):
        return self.get_full_name() or self.username

    @property
    def is_superadmin(self):
        return self.role == Role.SUPERADMIN

    @property
    def is_admin_or_above(self):
        return self.role in (Role.ADMIN, Role.SUPERADMIN)

    @property
    def is_therapist(self):
        return self.role == Role.THERAPIST

    def has_feature(self, name):
        if not self.is_active:
            return False
        if self.is_therapist:
            # A therapist login sees only their own page, whatever the switches say.
            return name == "therapist_self" and self.therapist_id is not None
        if name == "therapist_self":
            return False
        if self.is_superadmin:
            return True
        if name in SUPERADMIN_ONLY:
            return False
        if name in self.feature_overrides:
            return bool(self.feature_overrides[name])
        return name in ROLE_DEFAULTS.get(self.role, set())

    def allowed_clinics(self):
        from records.models import Clinic
        if self.is_therapist:
            return Clinic.objects.none()
        if self.is_superadmin:
            return Clinic.objects.all()
        return self.clinics.all()

    def can_access_clinic(self, clinic):
        if self.is_therapist:
            return False
        return self.is_superadmin or self.clinics.filter(pk=clinic.pk).exists()

    # --- lockout ---------------------------------------------------------
    def is_locked(self):
        return bool(self.locked_until and self.locked_until > timezone.now())

    def register_failure(self):
        self.failed_logins += 1
        if self.failed_logins >= settings.LOGIN_MAX_FAILURES:
            self.locked_until = timezone.now() + timedelta(minutes=settings.LOGIN_LOCK_MINUTES)
            self.failed_logins = 0
        self.save(update_fields=["failed_logins", "locked_until"])

    def clear_failures(self):
        if self.failed_logins or self.locked_until:
            self.failed_logins = 0
            self.locked_until = None
            self.save(update_fields=["failed_logins", "locked_until"])

    def clean(self):
        super().clean()
        if self.role == Role.SUPERADMIN:
            others = User.objects.filter(role=Role.SUPERADMIN).exclude(pk=self.pk)
            if others.exists():
                raise ValidationError("There can only be one super admin.")

    def save(self, *args, **kwargs):
        if self.role == Role.SUPERADMIN:
            self.is_staff = True
            self.is_superuser = True
            self.is_active = True
        super().save(*args, **kwargs)


class AuditLog(models.Model):
    """Append-only record of every important action."""

    when = models.DateTimeField(auto_now_add=True, db_index=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    username = models.CharField(max_length=150, blank=True)
    action = models.CharField(max_length=50, db_index=True)
    target = models.CharField(max_length=200, blank=True)
    old_value = models.JSONField(null=True, blank=True)
    new_value = models.JSONField(null=True, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ["-when"]

    def __str__(self):
        return f"{self.when:%Y-%m-%d %H:%M} {self.username} {self.action} {self.target}"

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Audit log entries cannot be changed.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Audit log entries cannot be deleted.")


def client_ip(request):
    if request is None:
        return None
    fwd = request.META.get("HTTP_X_FORWARDED_FOR")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


def audit(request, action, target="", old=None, new=None, user=None):
    u = user or (request.user if request is not None and request.user.is_authenticated else None)
    AuditLog.objects.create(
        user=u,
        username=u.username if u else "",
        action=action,
        target=str(target)[:200],
        old_value=old,
        new_value=new,
        ip=client_ip(request),
    )
