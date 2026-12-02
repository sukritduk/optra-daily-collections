import secrets
from io import BytesIO

import qrcode
import qrcode.image.svg
from django import forms
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from django_otp import login as otp_login
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from .models import User, audit

BACKUP_CODE_COUNT = 10


class LoginForm(forms.Form):
    username = forms.CharField(max_length=150, widget=forms.TextInput(attrs={"autofocus": True, "autocomplete": "username"}))
    password = forms.CharField(widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}))


class CodeForm(forms.Form):
    code = forms.CharField(
        max_length=20,
        widget=forms.TextInput(attrs={"autofocus": True, "autocomplete": "one-time-code", "inputmode": "numeric"}),
    )


def _safe_next(request):
    nxt = request.POST.get("next") or request.GET.get("next")
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
        return nxt
    return reverse("records:dashboard")


def login_view(request):
    if request.user.is_authenticated and request.user.is_verified():
        return redirect("records:dashboard")
    form = LoginForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        username = form.cleaned_data["username"].strip()
        existing = User.objects.filter(username__iexact=username).first()
        if existing and existing.is_locked():
            audit(request, "login_blocked_locked", target=existing.username, user=existing)
            form.add_error(None, "Too many wrong attempts. This account is locked for 15 minutes.")
        else:
            user = authenticate(request, username=existing.username if existing else username,
                                password=form.cleaned_data["password"])
            if user is None:
                if existing:
                    existing.register_failure()
                    audit(request, "login_failed", target=existing.username, user=existing)
                form.add_error(None, "Wrong username or password.")
            else:
                user.clear_failures()
                login(request, user)
                request.session["next_after_two_step"] = _safe_next(request)
                return redirect("accounts:two_step")
    return render(request, "accounts/login.html", {"form": form, "next": request.GET.get("next", "")})


def _confirmed_totp(user):
    return TOTPDevice.objects.filter(user=user, confirmed=True).first()


@login_required
def two_step(request):
    """Ask for the authenticator code, or send a first-timer to set-up."""
    user = request.user
    if user.is_verified():
        return redirect(request.session.pop("next_after_two_step", reverse("records:dashboard")))
    device = _confirmed_totp(user)
    if device is None:
        return redirect("accounts:two_step_setup")

    form = CodeForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        code = form.cleaned_data["code"].replace(" ", "").strip()
        if user.is_locked():
            form.add_error(None, "Too many wrong attempts. This account is locked for 15 minutes.")
        else:
            used = None
            if device.verify_token(code):
                used = device
            else:
                static = StaticDevice.objects.filter(user=user, confirmed=True).first()
                if static and static.verify_token(code.lower()):
                    used = static
            if used:
                user.clear_failures()
                otp_login(request, used)
                audit(request, "login", new={"method": "backup_code" if used is not device else "authenticator"})
                if isinstance(used, StaticDevice):
                    remaining = used.token_set.count()
                    messages.warning(
                        request,
                        f"You signed in with a backup code. {remaining} backup codes left. "
                        "If you lost your phone, ask Sukrit to reset your two-step login.",
                    )
                return redirect(request.session.pop("next_after_two_step", reverse("records:dashboard")))
            user.register_failure()
            audit(request, "two_step_failed")
            if user.is_locked():
                logout(request)
                messages.error(request, "Too many wrong codes. The account is locked for 15 minutes.")
                return redirect("accounts:login")
            form.add_error("code", "That code is not right. Wait a few seconds, then type the newest code from your app.")
    return render(request, "accounts/two_step.html", {"form": form})


def _qr_svg(uri):
    img = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, box_size=8)
    buf = BytesIO()
    img.save(buf)
    return buf.getvalue().decode()


@login_required
def two_step_setup(request):
    """First login: scan a QR code, confirm one code, get backup codes."""
    user = request.user
    if _confirmed_totp(user):
        return redirect("accounts:two_step")
    device = TOTPDevice.objects.filter(user=user, confirmed=False).first()
    if device is None:
        device = TOTPDevice.objects.create(user=user, name="Authenticator app", confirmed=False)

    form = CodeForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        code = form.cleaned_data["code"].replace(" ", "")
        if device.verify_token(code):
            device.confirmed = True
            device.save()
            codes = _new_backup_codes(user)
            otp_login(request, device)
            audit(request, "two_step_setup_done")
            request.session["fresh_backup_codes"] = codes
            return redirect("accounts:backup_codes")
        form.add_error("code", "That code is not right. Wait a few seconds, then type the newest code from your app.")

    uri = device.config_url
    return render(request, "accounts/two_step_setup.html", {
        "form": form,
        "qr_svg": _qr_svg(uri),
        "secret": _b32(device),
    })


def _b32(device):
    import base64
    return base64.b32encode(device.bin_key).decode().rstrip("=")


def _new_backup_codes(user):
    StaticDevice.objects.filter(user=user).delete()
    static = StaticDevice.objects.create(user=user, name="Backup codes", confirmed=True)
    codes = []
    for _ in range(BACKUP_CODE_COUNT):
        raw = secrets.token_hex(4)  # 8 hex characters
        code = f"{raw[:4]}-{raw[4:]}"
        StaticToken.objects.create(device=static, token=code)
        codes.append(code)
    return codes


@login_required
def backup_codes(request):
    codes = request.session.pop("fresh_backup_codes", None)
    if not codes:
        return redirect("records:dashboard")
    return render(request, "accounts/backup_codes.html", {"codes": codes})


@login_required
@require_POST
def regenerate_backup_codes(request):
    if not request.user.is_verified():
        return redirect("accounts:two_step")
    request.session["fresh_backup_codes"] = _new_backup_codes(request.user)
    audit(request, "backup_codes_regenerated")
    return redirect("accounts:backup_codes")


@login_required
def password_change(request):
    if not request.user.is_verified():
        return redirect("accounts:two_step")
    form = PasswordChangeForm(request.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        user.must_change_password = False
        user.save(update_fields=["must_change_password"])
        update_session_auth_hash(request, user)
        audit(request, "password_changed")
        messages.success(request, "Password changed.")
        return redirect("records:dashboard")
    return render(request, "accounts/password_change.html", {"form": form})


@login_required
def account(request):
    if not request.user.is_verified():
        return redirect("accounts:two_step")
    static = StaticDevice.objects.filter(user=request.user).first()
    return render(request, "accounts/account.html", {
        "backup_left": static.token_set.count() if static else 0,
    })


@require_POST
def logout_view(request):
    if request.user.is_authenticated:
        audit(request, "logout")
    logout(request)
    return redirect("accounts:login")


def reset_two_step(user):
    """Remove someone's authenticator and backup codes; they re-scan at next login."""
    TOTPDevice.objects.filter(user=user).delete()
    StaticDevice.objects.filter(user=user).delete()
