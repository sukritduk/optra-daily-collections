"""User management: create logins, choose clinics and features, resets."""
import secrets

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render

from records.views import feature_required

from .models import FEATURES, ROLE_DEFAULTS, SUPERADMIN_ONLY, Role, User, audit
from .views import reset_two_step


def _manageable(request):
    me = request.user
    qs = User.objects.exclude(role=Role.SUPERADMIN).prefetch_related("clinics")
    if me.is_superadmin:
        return qs
    # An admin with this feature only manages receptionists at their own clinics.
    return qs.filter(role=Role.USER).filter(
        Q(clinics__in=me.clinics.all()) | Q(clinics__isnull=True)
    ).distinct()


def _roles_for(me):
    if me.is_superadmin:
        return [(Role.USER.value, Role.USER.label), (Role.ADMIN.value, Role.ADMIN.label)]
    return [(Role.USER.value, Role.USER.label)]


def _temp_password():
    words = secrets.token_urlsafe(9).replace("-", "x").replace("_", "y")
    return f"Optra-{words}"


def _access_snapshot(u):
    return {
        "role": u.role, "active": u.is_active, "clinics": sorted(c.name for c in u.clinics.all()),
        "features": u.feature_overrides, "name": u.get_full_name(),
    }


@feature_required("manage_users")
def user_list(request):
    return render(request, "accounts/users.html", {"users": _manageable(request)})


@feature_required("manage_users")
def user_edit(request, pk=None):
    me = request.user
    target = get_object_or_404(_manageable(request), pk=pk) if pk else None
    clinics = me.allowed_clinics()
    roles = _roles_for(me)
    errors = {}
    if request.method == "POST":
        username = (request.POST.get("username") or "").strip()
        role = request.POST.get("role")
        if role not in dict(roles):
            raise PermissionDenied
        chosen = list(clinics.filter(id__in=request.POST.getlist("clinics")))
        if target is None:
            if not username or not username.replace(".", "").replace("_", "").isalnum():
                errors["username"] = "Use letters, numbers, dots or underscores."
            elif User.objects.filter(username__iexact=username).exists():
                errors["username"] = "That username is taken."
        if not chosen:
            errors["clinics"] = "Choose at least one clinic."
        if not errors:
            old = _access_snapshot(target) if target else None
            creating = target is None
            if creating:
                target = User(username=username)
                temp = _temp_password()
                target.set_password(temp)
                target.must_change_password = True
            target.first_name = (request.POST.get("first_name") or "").strip()[:150]
            target.last_name = (request.POST.get("last_name") or "").strip()[:150]
            target.role = role
            if not creating:
                target.is_active = request.POST.get("is_active") == "on"
            if me.is_superadmin:
                overrides = {}
                for f in FEATURES:
                    v = request.POST.get(f"feat_{f}", "default")
                    if v in ("on", "off") and f not in SUPERADMIN_ONLY:
                        overrides[f] = v == "on"
                target.feature_overrides = overrides
            target.save()
            # Keep clinics the editor cannot see (an admin editing a shared user).
            hidden = [c for c in target.clinics.all() if c not in list(clinics)]
            target.clinics.set(chosen + hidden)
            if creating:
                audit(request, "user_created", target=target.username, new=_access_snapshot(target))
                return render(request, "accounts/temp_password.html", {"target": target, "password": temp, "new": True})
            audit(request, "user_access_changed", target=target.username, old=old, new=_access_snapshot(target))
            messages.success(request, f"Saved {target}.")
            return redirect("accounts:users")
    feature_rows = []
    if me.is_superadmin:
        role = target.role if target else Role.USER
        for f, label in FEATURES.items():
            if f in SUPERADMIN_ONLY:
                continue
            ov = (target.feature_overrides if target else {}).get(f)
            feature_rows.append({
                "key": f, "label": label,
                "default": f in ROLE_DEFAULTS[Role(role)],
                "value": "default" if ov is None else ("on" if ov else "off"),
            })
    return render(request, "accounts/user_edit.html", {
        "target": target, "clinics": clinics, "roles": roles, "errors": errors, "post": request.POST,
        "feature_rows": feature_rows,
        "target_clinic_ids": [c.id for c in target.clinics.all()] if target else [],
    })


@feature_required("manage_users")
def user_action(request, pk):
    if request.method != "POST":
        return redirect("accounts:users")
    target = get_object_or_404(_manageable(request), pk=pk)
    action = request.POST.get("action")
    if action == "reset_password":
        temp = _temp_password()
        target.set_password(temp)
        target.must_change_password = True
        target.save()
        audit(request, "password_reset", target=target.username)
        return render(request, "accounts/temp_password.html", {"target": target, "password": temp})
    if action == "unlock":
        target.failed_logins = 0
        target.locked_until = None
        target.save(update_fields=["failed_logins", "locked_until"])
        audit(request, "user_unlocked", target=target.username)
        messages.success(request, f"{target} can sign in again.")
    elif action == "reset_two_step":
        if not request.user.has_feature("reset_two_step"):
            raise PermissionDenied
        reset_two_step(target)
        audit(request, "two_step_reset", target=target.username)
        messages.success(request, f"{target} will scan a new QR code at their next sign-in.")
    return redirect("accounts:users")
