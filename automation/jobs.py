"""Scheduled jobs. `python manage.py run_jobs` runs whatever is due; schedule it hourly.

Every job is safe to run again: it checks what was already done first.
"""
import gzip
import io
import logging
import os
import tarfile
import tempfile
from datetime import datetime, time, timedelta

from django.conf import settings
from django.core.management import call_command
from django.db import models
from django.utils import timezone

from accounts.models import Role, User
from corporate.models import CorporateLog
from expenses.models import Expense, ExpenseFile
from records.models import Attachment, Clinic, DailyEntry

from . import telegram
from .crypto import encrypt_bytes, encrypt_stream
from .models import BackupLog, SummaryLog, SystemSettings
from .storage import StorageError, get_target, md5_of
from .summary import build_summary

log = logging.getLogger(__name__)

ROOT_FOLDER = "Optra Clinic App Backups"
FULL_PREFIX = "optra-full-"
DB_PREFIX = "optra-db-"
# Hours (IST) when the heavy backups may run. A free PythonAnywhere account allows only one
# daily scheduled task, so a trial can set BACKUP_HOURS=21 to run them with the 9:30 PM job.
NIGHT_HOURS = [int(h) for h in os.environ.get("BACKUP_HOURS", "1,2,3,4,5").split(",") if h.strip().isdigit()]


def local_now():
    return timezone.localtime()


# --- Telegram summary ------------------------------------------------------------

def _clinics_for(user):
    return user.allowed_clinics().filter(active=True).order_by("name")


def send_summary(day, cfg=None, force=False):
    """Send the summary for `day` to every linked admin. Returns (sent_count, error or '')."""
    cfg = cfg or SystemSettings.load()
    entry_log, _ = SummaryLog.objects.get_or_create(date=day)
    if entry_log.sent_at and not force:
        return 0, ""
    entry_log.attempts += 1
    entry_log.last_attempt_at = timezone.now()
    if not cfg.telegram_ready:
        entry_log.last_error = "Telegram bot is not set up."
        entry_log.save()
        return 0, entry_log.last_error
    recipients = list(telegram.summary_recipients())
    if not recipients:
        entry_log.last_error = "Nobody has linked Telegram yet."
        entry_log.save()
        return 0, entry_log.last_error
    sent, errors = 0, []
    for u in recipients:
        try:
            telegram.send(cfg.telegram_token, u.telegram.chat_id, build_summary(day, _clinics_for(u), corporate=u.has_feature("corporate_logs"),
                                                                            expenses=u.has_feature("view_expenses")))
            sent += 1
        except telegram.TelegramError as exc:
            errors.append(f"{u}: {exc}")
    if sent:
        entry_log.sent_at = timezone.now()
    entry_log.last_error = "; ".join(errors)
    entry_log.save()
    return sent, entry_log.last_error


def send_corrections(cfg=None, days_back=5):
    """If an entry was added or edited after its day's summary went out, send a short correction."""
    cfg = cfg or SystemSettings.load()
    if not cfg.telegram_ready:
        return 0
    count = 0
    since = timezone.localdate() - timedelta(days=days_back)
    for slog in SummaryLog.objects.filter(date__gte=since, sent_at__isnull=False):
        after = max(filter(None, [slog.sent_at, slog.correction_sent_at]))
        changed = DailyEntry.objects.filter(date=slog.date).filter(
            models.Q(submitted_at__gt=after) | models.Q(updated_at__gt=after)).select_related("clinic")
        changed = list(changed)
        corp_changed = list(CorporateLog.objects.filter(date=slog.date).filter(
            models.Q(submitted_at__gt=after) | models.Q(updated_at__gt=after)).select_related("corporate"))
        # Expenses: one added after the summary went out for that day (dated that
        # day, or an earlier date added that day), or edited by an admin afterwards.
        exp_changed = list(Expense.objects.filter(
            models.Q(added_on=slog.date, submitted_at__gt=after)
            | (models.Q(updated_at__gt=after) & (models.Q(date=slog.date) | models.Q(added_on=slog.date)))
        ).select_related("clinic"))
        if not changed and not corp_changed and not exp_changed:
            continue
        for u in telegram.summary_recipients():
            mine = [e.clinic.name for e in changed if u.can_access_clinic(e.clinic)]
            if u.has_feature("corporate_logs"):
                mine += [l.corporate.name for l in corp_changed]
            if u.has_feature("view_expenses"):
                mine += [f"{x.clinic.name} expenses" for x in exp_changed if u.can_access_clinic(x.clinic)]
            if not mine:
                continue
            names = ", ".join(sorted(set(mine)))
            text = build_summary(slog.date, _clinics_for(u), heading=f"Correction ({names} changed)",
                                 corporate=u.has_feature("corporate_logs"), expenses=u.has_feature("view_expenses"))
            try:
                telegram.send(cfg.telegram_token, u.telegram.chat_id, text)
            except telegram.TelegramError as exc:
                log.warning("correction to %s failed: %s", u, exc)
        slog.correction_sent_at = timezone.now()
        slog.save(update_fields=["correction_sent_at"])
        count += 1
    return count


def alert_superadmin(text, cfg=None):
    cfg = cfg or SystemSettings.load()
    chat = telegram.superadmin_chat()
    if cfg.telegram_ready and chat:
        try:
            telegram.send(cfg.telegram_token, chat, text)
        except telegram.TelegramError as exc:
            log.warning("alert failed: %s", exc)


# --- Drive folders -----------------------------------------------------------------

def ensure_folders(target, cfg):
    if not cfg.drive_root_folder_id or isinstance_local(target):
        cfg.drive_root_folder_id = target.ensure_folder(ROOT_FOLDER)
        cfg.drive_backup_folder_id = target.ensure_folder("Full backups", cfg.drive_root_folder_id)
        cfg.drive_db_folder_id = target.ensure_folder("Nightly database", cfg.drive_root_folder_id)
        cfg.drive_archive_folder_id = target.ensure_folder("Photo archive", cfg.drive_root_folder_id)
        cfg.save()
    return cfg


def isinstance_local(target):
    from .storage import LocalTarget
    return isinstance(target, LocalTarget)


def _dump_database():
    buf = io.StringIO()
    call_command("dumpdata", "--natural-foreign", "--natural-primary",
                 "--exclude=sessions", "--exclude=admin.logentry", "--exclude=contenttypes",
                 "--exclude=auth.permission", "--indent=1", stdout=buf)
    return gzip.compress(buf.getvalue().encode("utf-8"))


def _upload_verified(target, local_path, name, folder):
    """Upload, then prove the copy on Drive is identical. Deletes the copy if not."""
    local_md5 = md5_of(local_path)
    result = target.upload(local_path, name, folder)
    if result["md5"] != local_md5:
        target.delete(result["id"])
        raise StorageError(f"Checksum mismatch after uploading {name}; the copy was removed.")
    return result


# --- nightly database copy ---------------------------------------------------------

def nightly_db_backup(cfg=None):
    cfg = cfg or SystemSettings.load()
    target = get_target(cfg)
    if target is None:
        return None
    rec = BackupLog.objects.create(kind=BackupLog.Kind.DB)
    try:
        ensure_folders(target, cfg)
        name = f"{DB_PREFIX}{local_now():%Y%m%d-%H%M}.bin"
        data = encrypt_bytes(_dump_database())
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(data)
        try:
            res = _upload_verified(target, tmp.name, name, cfg.drive_db_folder_id)
        finally:
            os.unlink(tmp.name)
        # keep the newest N
        existing = sorted(target.list(cfg.drive_db_folder_id, DB_PREFIX), key=lambda f: f["name"])
        for old in existing[:-cfg.nightly_db_keep]:
            target.delete(old["id"])
        rec.ok, rec.size, rec.remote_name, rec.remote_id = True, res["size"], name, res["id"]
    except Exception as exc:  # noqa: BLE001 - every failure is logged and alerted
        rec.detail = str(exc)[:2000]
        alert_superadmin(f"⚠️ Nightly database copy FAILED: {rec.detail[:300]}", cfg)
    rec.finished_at = timezone.now()
    rec.save()
    return rec


# --- full backup every 15 days -----------------------------------------------------

def full_backup(cfg=None):
    """Database + every photo still on the server, encrypted, uploaded, verified, then old one deleted."""
    cfg = cfg or SystemSettings.load()
    target = get_target(cfg)
    if target is None:
        return None
    rec = BackupLog.objects.create(kind=BackupLog.Kind.FULL)
    tmpdir = tempfile.mkdtemp()
    try:
        ensure_folders(target, cfg)
        tar_path = os.path.join(tmpdir, "backup.tar.gz")
        photo_count = 0
        with tarfile.open(tar_path, "w:gz") as tar:
            db = _dump_database()
            info = tarfile.TarInfo("database.json.gz")
            info.size = len(db)
            tar.addfile(info, io.BytesIO(db))
            for att in _stored_files(Attachment.objects.exclude(file=""), ExpenseFile.objects.exclude(file="")):
                path = os.path.join(settings.MEDIA_ROOT, att.file.name)
                if os.path.exists(path):
                    tar.add(path, arcname=f"media/{att.file.name}")
                    photo_count += 1
        enc_path = os.path.join(tmpdir, "backup.bin")
        with open(tar_path, "rb") as src, open(enc_path, "wb") as dst:
            encrypt_stream(src, dst)
        os.unlink(tar_path)
        name = f"{FULL_PREFIX}{local_now():%Y%m%d-%H%M}.bin"
        res = _upload_verified(target, enc_path, name, cfg.drive_backup_folder_id)
        # Only now, with the new copy proven good, remove older full backups.
        for old in target.list(cfg.drive_backup_folder_id, FULL_PREFIX):
            if old["id"] != res["id"]:
                target.delete(old["id"])
        rec.ok, rec.size, rec.remote_name, rec.remote_id = True, res["size"], name, res["id"]
        rec.detail = f"{photo_count} photos"
        mb = res["size"] / (1024 * 1024)
        alert_superadmin(f"✅ Backup OK, {mb:.0f} MB, {local_now():%d %b}", cfg)
    except Exception as exc:  # noqa: BLE001
        rec.detail = str(exc)[:2000]
        alert_superadmin(f"⚠️ Full backup FAILED. The previous backup is untouched. Will retry. ({rec.detail[:300]})", cfg)
    finally:
        for f in os.listdir(tmpdir):
            os.unlink(os.path.join(tmpdir, f))
        os.rmdir(tmpdir)
    rec.finished_at = timezone.now()
    rec.save()
    return rec


# --- photo archive and cleanup -----------------------------------------------------

def _stored_files(*querysets):
    """Entry photos and expense bills are archived, backed up and cleaned up the same way."""
    for qs in querysets:
        yield from qs.iterator() if hasattr(qs, "iterator") else qs

def archive_photos(cfg=None, limit=500):
    """Copy each new photo to the Drive archive once, encrypted and checked."""
    cfg = cfg or SystemSettings.load()
    target = get_target(cfg)
    if target is None:
        return 0
    ensure_folders(target, cfg)
    done = 0
    errors = []
    for att in _stored_files(Attachment.objects.filter(archived_at__isnull=True).exclude(file="")[:limit],
                             ExpenseFile.objects.filter(archived_at__isnull=True).exclude(file="")[:limit]):
        try:
            with att.file.open("rb") as f:
                data = encrypt_bytes(f.read())
            with tempfile.NamedTemporaryFile(delete=False) as tmp:
                tmp.write(data)
            try:
                prefix = "exp" if isinstance(att, ExpenseFile) else "att"
                res = _upload_verified(target, tmp.name, f"{prefix}-{att.id}-{att.sha256[:12]}.bin",
                                       cfg.drive_archive_folder_id)
            finally:
                os.unlink(tmp.name)
            att.archived_at = timezone.now()
            att.archive_ref = res["id"]
            att.save(update_fields=["archived_at", "archive_ref"])
            done += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{'bill ' if isinstance(att, ExpenseFile) else ''}{att.id}: {exc}")
    if done or errors:
        BackupLog.objects.create(kind=BackupLog.Kind.ARCHIVE, ok=not errors, finished_at=timezone.now(),
                                 detail=f"{done} archived" + (f"; errors: {'; '.join(errors)[:1500]}" if errors else ""))
    return done


def cleanup_photos(cfg=None):
    """Remove photos older than the retention period from the server, only if archived."""
    cfg = cfg or SystemSettings.load()
    days = max(60, cfg.photo_retention_days)
    cutoff = timezone.now() - timedelta(days=days)
    removed = 0
    old_files = dict(uploaded_at__lt=cutoff, archived_at__isnull=False, removed_from_server_at__isnull=True)
    for att in _stored_files(Attachment.objects.filter(**old_files).exclude(file=""),
                             ExpenseFile.objects.filter(**old_files).exclude(file="")):
        att.file.delete(save=False)
        att.file = ""
        att.removed_from_server_at = timezone.now()
        att.save(update_fields=["file", "removed_from_server_at"])
        removed += 1
    if removed:
        BackupLog.objects.create(kind=BackupLog.Kind.CLEANUP, ok=True, finished_at=timezone.now(),
                                 detail=f"{removed} photos removed from server (kept in archive)")
    return removed


def fetch_archived(att, cfg=None):
    from .crypto import decrypt_bytes
    target = get_target(cfg)
    if target is None or not att.archive_ref:
        return None
    return decrypt_bytes(target.download(att.archive_ref))


# --- the hourly runner -------------------------------------------------------------

def _last_ok(kind):
    return BackupLog.objects.filter(kind=kind, ok=True).order_by("-started_at").first()


def run_due(now=None, out=print):
    now = now or local_now()
    cfg = SystemSettings.load()
    today = now.date()

    if cfg.telegram_ready:
        try:
            telegram.process_updates(cfg)
        except telegram.TelegramError as exc:
            out(f"telegram updates: {exc}")

    summary_at = timezone.make_aware(datetime.combine(today, time(cfg.summary_hour, cfg.summary_minute)))
    if now >= summary_at:
        sent, err = send_summary(today, cfg)
        if sent:
            out(f"summary sent to {sent}")
        elif err:
            out(f"summary not sent: {err}")
    n = send_corrections(cfg)
    if n:
        out(f"{n} corrections sent")

    if get_target(cfg) is None:
        out("backups: no backup target set up yet")
        return
    try:
        archived = archive_photos(cfg)
    except Exception as exc:  # never let photo archiving stop the backups below
        archived = 0
        out(f"photo archive failed: {exc}")
    if archived:
        out(f"{archived} photos archived")
    if now.hour in NIGHT_HOURS:
        last_db = _last_ok(BackupLog.Kind.DB)
        if not last_db or timezone.localtime(last_db.started_at).date() < today:
            rec = nightly_db_backup(cfg)
            out(f"nightly db: {'OK' if rec and rec.ok else 'FAILED'}")
        last_full = _last_ok(BackupLog.Kind.FULL)
        if not last_full or now - last_full.started_at >= timedelta(days=cfg.full_backup_every_days):
            last_try = BackupLog.objects.filter(kind=BackupLog.Kind.FULL).order_by("-started_at").first()
            if not last_try or timezone.localtime(last_try.started_at).date() < today or last_try.ok:
                rec = full_backup(cfg)  # a failure retries the next night
                out(f"full backup: {'OK' if rec and rec.ok else 'FAILED'}")
        removed = cleanup_photos(cfg)
        if removed:
            out(f"{removed} old photos removed from server")


def summary_problem():
    """For the red banner: a summary that should have gone out but did not (yesterday, or today after 10:45 PM)."""
    cfg = SystemSettings.load()
    first = SummaryLog.objects.order_by("date").first()
    if not cfg.telegram_ready or first is None:
        return None  # not set up yet; the System page says so
    now = local_now()
    summary_at = timezone.make_aware(datetime.combine(now.date(), time(cfg.summary_hour, cfg.summary_minute)))
    days = [now.date() - timedelta(days=1)]
    if now >= summary_at + timedelta(minutes=75):
        days.append(now.date())
    for d in days:
        if d < first.date:
            continue
        slog = SummaryLog.objects.filter(date=d).first()
        if slog is None or not slog.sent_at:
            return d, (slog.last_error if slog and slog.last_error else "The summary job did not run.")
    return None
