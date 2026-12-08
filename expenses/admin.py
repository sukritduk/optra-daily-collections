from django.contrib import admin

from .models import Expense, ExpenseFile


class ExpenseFileInline(admin.TabularInline):
    model = ExpenseFile
    extra = 0
    fields = ["original_name", "content_type", "size", "uploaded_at", "archived_at", "removed_from_server_at"]
    readonly_fields = fields
    can_delete = False


@admin.register(Expense)
class ExpenseAdmin(admin.ModelAdmin):
    list_display = ("date", "clinic", "details", "amount_paise", "mode", "submitted_by", "submitted_at")
    list_filter = ("clinic", "mode")
    date_hierarchy = "date"
    inlines = [ExpenseFileInline]
    readonly_fields = ("added_on", "submitted_by", "submitted_at", "updated_at", "updated_by")
