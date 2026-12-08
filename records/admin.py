from django.contrib import admin

from .models import (
    Attachment, AttachmentType, Clinic, DailyEntry, EntryPayment, PaymentMethod, SessionRow, Therapist,
)


class PaymentMethodInline(admin.TabularInline):
    model = PaymentMethod
    extra = 0


class AttachmentTypeInline(admin.TabularInline):
    model = AttachmentType
    extra = 0

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        # Only offer the payment methods of the clinic being edited. On a new
        # clinic there are none saved yet: save first, then link them.
        if db_field.name == "payment_method":
            obj_id = request.resolver_match.kwargs.get("object_id") if request.resolver_match else None
            kwargs["queryset"] = PaymentMethod.objects.filter(clinic_id=obj_id) if obj_id else PaymentMethod.objects.none()
            kwargs.setdefault("help_text", "Only this clinic's payment methods. On a new clinic, save first, then come back to choose.")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(Clinic)
class ClinicAdmin(admin.ModelAdmin):
    list_display = ["name", "has_roster", "cap_30", "cap_60", "cap_home", "cap_group", "expenses_enabled", "active"]
    inlines = [PaymentMethodInline, AttachmentTypeInline]


@admin.register(Therapist)
class TherapistAdmin(admin.ModelAdmin):
    list_display = ["name", "active_from", "active_to", "is_current"]
    list_filter = ["clinics"]
    filter_horizontal = ["clinics"]

    def has_delete_permission(self, request, obj=None):
        return False  # set an end date instead, so history stays


class EntryPaymentInline(admin.TabularInline):
    model = EntryPayment
    extra = 0


class SessionRowInline(admin.TabularInline):
    model = SessionRow
    extra = 0


class AttachmentInline(admin.TabularInline):
    model = Attachment
    extra = 0
    fields = ["type", "original_name", "sha256", "uploaded_at", "duplicate_of"]
    readonly_fields = fields


@admin.register(DailyEntry)
class DailyEntryAdmin(admin.ModelAdmin):
    list_display = ["date", "clinic", "submitted_by", "submitted_at", "is_late", "has_duplicate_file"]
    list_filter = ["clinic", "is_late", "has_duplicate_file"]
    date_hierarchy = "date"
    inlines = [EntryPaymentInline, SessionRowInline, AttachmentInline]
    readonly_fields = ["submitted_by", "submitted_at"]

    def has_change_permission(self, request, obj=None):
        return False  # edits go through the app so they are logged (Phase 2)

    def has_delete_permission(self, request, obj=None):
        return False
