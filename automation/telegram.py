"""Talking to Telegram: sending messages and linking a person's Telegram chat."""
from datetime import timedelta

import requests
from django.utils import timezone

from accounts.models import Role, User

API = "https://api.telegram.org/bot{token}/{method}"
TIMEOUT = 20
MAX_LEN = 4000  # Telegram's limit is 4096 characters per message


class TelegramError(Exception):
    pass


def call(token, method, **params):
    try:
        r = requests.post(API.format(token=token, method=method), json=params, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise TelegramError(f"Could not reach Telegram: {exc.__class__.__name__}") from exc
    try:
        data = r.json()
    except ValueError as exc:
        raise TelegramError(f"Telegram answered {r.status_code}") from exc
    if not data.get("ok"):
        raise TelegramError(data.get("description", "Telegram refused the request"))
    return data["result"]


def split_message(text):
    parts, current = [], ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > MAX_LEN:
            parts.append(current)
            current = ""
        current += line + "\n"
    if current.strip():
        parts.append(current)
    return parts


def send(token, chat_id, text):
    for part in split_message(text):
        call(token, "sendMessage", chat_id=chat_id, text=part, disable_web_page_preview=True)


def check_token(token):
    me = call(token, "getMe")
    return me.get("username", "")


def summary_recipients():
    """Admins and the super admin who have linked Telegram. Receptionists never get it."""
    return (User.objects.filter(is_active=True, role__in=[Role.ADMIN, Role.SUPERADMIN],
                                telegram__chat_id__gt="")
            .select_related("telegram"))


def superadmin_chat():
    u = User.objects.filter(role=Role.SUPERADMIN, telegram__chat_id__gt="").select_related("telegram").first()
    return u.telegram.chat_id if u else None


def process_updates(cfg):
    """Read messages sent to the bot and link anyone who sent '/start <code>'. Returns how many linked."""
    from .models import TelegramLink

    if not cfg.telegram_ready:
        return 0
    token = cfg.telegram_token
    updates = call(token, "getUpdates", offset=cfg.telegram_last_update_id + 1, timeout=0,
                   allowed_updates=["message"])
    linked = 0
    for u in updates:
        cfg.telegram_last_update_id = max(cfg.telegram_last_update_id, u["update_id"])
        msg = u.get("message") or {}
        text = (msg.get("text") or "").strip()
        chat = msg.get("chat") or {}
        if chat.get("type") != "private" or not text.startswith("/start"):
            continue
        code = text[len("/start"):].strip()
        if not code:
            send(token, chat["id"], "Hello! To link this chat, use the link button on your account page in the Daily Collection Log app.")
            continue
        cutoff = timezone.now() - timedelta(hours=1)
        link = TelegramLink.objects.filter(link_code=code, code_created_at__gte=cutoff).select_related("user").first()
        if not link or not link.user.is_admin_or_above or not link.user.is_active:
            send(token, chat["id"], "That link code is not valid or has expired. Make a new one in the app.")
            continue
        link.chat_id = str(chat["id"])
        link.link_code = ""
        link.linked_at = timezone.now()
        link.save()
        linked += 1
        send(token, chat["id"], f"Linked to {link.user}. You will get the daily summary here at "
                                f"{cfg.summary_hour % 12 or 12}:{cfg.summary_minute:02d} "
                                f"{'PM' if cfg.summary_hour >= 12 else 'AM'}.")
    cfg.save(update_fields=["telegram_last_update_id"])
    return linked
