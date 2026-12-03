"""System page: Telegram bot, Google Drive, backups. Super admin only (except Telegram linking)."""
import secrets
from urllib.parse import urlencode

import requests
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.models import audit
from records.views import feature_required

from . import jobs, telegram
from .models import BackupLog, SummaryLog, SystemSettings, TelegramLink
from .storage import AUTH_URL, DRIVE_SCOPE, TOKEN_URL, get_target
from .summary import build_summary


@feature_required("system_settings")
def system(request):
    cfg = SystemSettings.load()
    today = timezone.localdate()
    from records.models import Clinic
    preview = build_summary(today, Clinic.objects.filter(active=True).order_by("name"), corporate=True)
    return render(request, "automation/system.html", {
        "cfg": cfg,
        "target": get_target(cfg),
        "logs": BackupLog.objects.all()[:15],
        "summaries": SummaryLog.objects.all()[:10],
        "recipients": telegram.summary_recipients(),
        "preview": preview,
        "redirect_uri": request.build_absolute_uri(reverse("automation:drive_callback")),
        "last_full": BackupLog.objects.filter(kind=BackupLog.Kind.FULL, ok=True).first(),
    })


@require_POST
@feature_required("system_settings")
def system_action(request):
    cfg = SystemSettings.load()
    action = request.POST.get("action")
    if action == "telegram_token":
        token = (request.POST.get("token") or "").strip()
        try:
            username = telegram.check_token(token)
        except telegram.TelegramError as exc:
            messages.error(request, f"Telegram did not accept that token: {exc}")
        else:
            cfg.telegram_token = token
            cfg.telegram_bot_username = username
            cfg.telegram_last_update_id = 0
            cfg.save()
            audit(request, "telegram_bot_set", new={"bot": username})
            messages.success(request, f"Bot @{username} connected. Now link your own Telegram below.")
    elif action == "summary_time":
        try:
            hh, mm = [int(x) for x in request.POST.get("time", "21:30").split(":")]
            assert 0 <= hh < 24 and 0 <= mm < 60
        except (ValueError, AssertionError):
            messages.error(request, "Enter a time like 21:30.")
        else:
            cfg.summary_hour, cfg.summary_minute = hh, mm
            cfg.save()
            audit(request, "summary_time_set", new={"time": f"{hh:02d}:{mm:02d}"})
            messages.success(request, "Summary time saved.")
    elif action == "send_summary_now":
        sent, err = jobs.send_summary(timezone.localdate(), cfg, force=True)
        if sent:
            messages.success(request, f"Today's summary sent to {sent} {'person' if sent == 1 else 'people'}.")
        else:
            messages.error(request, f"Not sent: {err}")
    elif action == "drive_client":
        cfg.drive_client_id = (request.POST.get("client_id") or "").strip()
        secret = (request.POST.get("client_secret") or "").strip()
        if secret:
            cfg.drive_client_secret = secret
        cfg.save()
        messages.success(request, "Google client saved. Now press Connect Google Drive.")
    elif action == "drive_disconnect":
        cfg.drive_refresh_token_enc = ""
        cfg.drive_account_email = ""
        cfg.drive_root_folder_id = ""
        cfg.save()
        audit(request, "drive_disconnected")
        messages.info(request, "Google Drive disconnected. Backups are paused.")
    elif action == "retention":
        try:
            days = int(request.POST.get("days", "90"))
        except ValueError:
            days = 90
        cfg.photo_retention_days = min(max(days, 60), 365)
        cfg.save()
        audit(request, "retention_set", new={"days": cfg.photo_retention_days})
        messages.success(request, f"Photos stay on the server for {cfg.photo_retention_days} days.")
    elif action == "backup_now":
        rec = jobs.full_backup(cfg)
        if rec is not None and rec.ok:
            try:
                jobs.archive_photos(cfg)
            except Exception as exc:  # backup itself is done; photo archiving retries nightly
                messages.warning(request, f"Photo archive will retry tonight: {str(exc)[:200]}")
        audit(request, "backup_run_manually", new={"ok": bool(rec and rec.ok)})
        if rec is None:
            messages.error(request, "Connect Google Drive first.")
        elif rec.ok:
            messages.success(request, f"Backup done and checked: {rec.remote_name}.")
        else:
            messages.error(request, f"Backup failed, previous backup untouched: {rec.detail[:300]}")
    return redirect("automation:system")


# --- Google Drive sign-in ----------------------------------------------------------

@feature_required("system_settings")
def drive_connect(request):
    cfg = SystemSettings.load()
    if not cfg.drive_client_id:
        messages.error(request, "Enter the Google client ID and secret first.")
        return redirect("automation:system")
    state = secrets.token_urlsafe(24)
    request.session["drive_oauth_state"] = state
    params = {
        "client_id": cfg.drive_client_id,
        "redirect_uri": request.build_absolute_uri(reverse("automation:drive_callback")),
        "response_type": "code",
        "scope": DRIVE_SCOPE + " openid email",
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return redirect(f"{AUTH_URL}?{urlencode(params)}")


@feature_required("system_settings")
def drive_callback(request):
    cfg = SystemSettings.load()
    if request.GET.get("state") != request.session.pop("drive_oauth_state", None):
        raise PermissionDenied
    if request.GET.get("error"):
        messages.error(request, f"Google sign-in was cancelled ({request.GET['error']}).")
        return redirect("automation:system")
    r = requests.post(TOKEN_URL, data={
        "code": request.GET.get("code", ""),
        "client_id": cfg.drive_client_id,
        "client_secret": cfg.drive_client_secret,
        "redirect_uri": request.build_absolute_uri(reverse("automation:drive_callback")),
        "grant_type": "authorization_code",
    }, timeout=30)
    data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or "refresh_token" not in data:
        messages.error(request, "Google did not give a lasting sign-in. Try Connect again.")
        return redirect("automation:system")
    cfg.drive_refresh_token = data["refresh_token"]
    try:
        info = requests.get("https://openidconnect.googleapis.com/v1/userinfo",
                            headers={"Authorization": f"Bearer {data['access_token']}"}, timeout=30).json()
        cfg.drive_account_email = info.get("email", "")
    except (requests.RequestException, ValueError):
        cfg.drive_account_email = ""
    cfg.drive_root_folder_id = ""  # folders are (re)found on the next backup
    cfg.save()
    audit(request, "drive_connected", new={"account": cfg.drive_account_email})
    messages.success(request, f"Google Drive connected{(' as ' + cfg.drive_account_email) if cfg.drive_account_email else ''}.")
    return redirect("automation:system")


# --- Telegram linking (any admin) --------------------------------------------------

@login_required
def telegram_link(request):
    user = request.user
    if not user.is_admin_or_above:
        raise PermissionDenied
    cfg = SystemSettings.load()
    link, _ = TelegramLink.objects.get_or_create(user=user)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "new_code":
            link.new_code()
        elif action == "check":
            try:
                n = telegram.process_updates(cfg)
            except telegram.TelegramError as exc:
                messages.error(request, f"Could not reach Telegram: {exc}")
            else:
                link.refresh_from_db()
                if link.is_linked:
                    audit(request, "telegram_linked")
                    messages.success(request, "Your Telegram is linked.")
                elif not n:
                    messages.warning(request, "Not linked yet. Did you press Start in Telegram?")
        elif action == "unlink":
            link.chat_id = ""
            link.save()
            audit(request, "telegram_unlinked")
            messages.info(request, "Telegram unlinked. You will not get summaries.")
        return redirect("automation:telegram_link")
    deep_link = None
    if cfg.telegram_bot_username and link.link_code:
        deep_link = f"https://t.me/{cfg.telegram_bot_username}?start={link.link_code}"
    return render(request, "automation/telegram_link.html", {"cfg": cfg, "link": link, "deep_link": deep_link})
