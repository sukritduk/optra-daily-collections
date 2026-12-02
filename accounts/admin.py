from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import urlencode

from .models import AuditLog, Role, User


def _admin_login(request, extra_context=None):
    # The settings area uses the app's own sign-in, with the two-step code.
    nxt = request.GET.get("next", "/settings/")
    return redirect(f"{reverse('accounts:login')}?{urlencode({'next': nxt})}")


def _admin_has_permission(request):
    u = request.user
    return u.is_active and u.is_authenticated and u.is_superadmin and u.is_verified()


admin.site.login = _admin_login
admin.site.has_permission = _admin_has_permission


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    list_display = ["username", "first_name", "last_name", "role", "is_active", "last_login"]
    list_filter = ["role", "is_active", "clinics"]
    fieldsets = (
        (None, {"fields": ("username", "password")}),
        ("Person", {"fields": ("first_name", "last_name", "email")}),
        ("Access", {"fields": ("role", "clinics", "feature_overrides", "is_active", "must_change_password")}),
        ("Sign-in", {"fields": ("failed_logins", "locked_until", "last_login", "date_joined")}),
    )
    add_fieldsets = (
        (None, {"fields": ("username", "password1", "password2", "role", "clinics")}),
    )
    filter_horizontal = ["clinics"]
    readonly_fields = ["last_login", "date_joined"]

    def has_delete_permission(self, request, obj=None):
        return False  # deactivate instead, so names stay on past records

    def get_readonly_fields(self, request, obj=None):
        ro = list(super().get_readonly_fields(request, obj))
        if obj is not None and obj.role == Role.SUPERADMIN:
            ro += ["role", "is_active"]
        return ro


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ["when", "username", "action", "target", "ip"]
    list_filter = ["action"]
    search_fields = ["username", "target"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
