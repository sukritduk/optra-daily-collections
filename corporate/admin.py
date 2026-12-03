from django.contrib import admin

from .models import Corporate, CorporateField, CorporateLog


class FieldInline(admin.TabularInline):
    model = CorporateField
    extra = 0


@admin.register(Corporate)
class CorporateAdmin(admin.ModelAdmin):
    list_display = ("name", "visit_days")
    filter_horizontal = ("physios",)
    inlines = [FieldInline]


@admin.register(CorporateLog)
class CorporateLogAdmin(admin.ModelAdmin):
    list_display = ("date", "corporate", "therapist", "visited", "submitted_at")
    list_filter = ("corporate",)
    date_hierarchy = "date"
