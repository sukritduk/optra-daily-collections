from django.contrib import admin

from .models import BackupLog, SummaryLog


@admin.register(BackupLog)
class BackupLogAdmin(admin.ModelAdmin):
    list_display = ["started_at", "kind", "ok", "size", "remote_name", "detail"]
    list_filter = ["kind", "ok"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(SummaryLog)
class SummaryLogAdmin(admin.ModelAdmin):
    list_display = ["date", "sent_at", "attempts", "last_error", "correction_sent_at"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
