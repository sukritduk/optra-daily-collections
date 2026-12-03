import os
import shutil
import tarfile
import tempfile
from datetime import datetime, time, timedelta
from io import BytesIO
from unittest import mock

from cryptography.fernet import Fernet
from django.conf import settings
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role, User
from automation import jobs, telegram
from automation.crypto import decrypt_bytes, decrypt_stream, encrypt_bytes
from automation.models import BackupLog, SummaryLog, SystemSettings, TelegramLink
from automation.storage import LocalTarget, StorageError
from automation.summary import build_summary
from records.models import Attachment, DailyEntry, DayStatus
from records.tests import EntryTestBase, verified_client


os.environ.setdefault("FIELD_ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ.setdefault("BACKUP_ENCRYPTION_KEY", Fernet.generate_key().decode())


class Sent:
    """Collects Telegram messages instead of sending them."""

    def __init__(self):
        self.messages = []

    def __call__(self, token, chat_id, text):
        self.messages.append((str(chat_id), text))


class AutomationBase(EntryTestBase):
    def setUp(self):
        super().setUp()
        self.backup_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.backup_dir, True)
        self.boss = User.objects.create_user("sukrit", password="x-very-long-pass-0", role=Role.SUPERADMIN)
        cfg = SystemSettings.load()
        cfg.telegram_token = "123:abc"
        cfg.telegram_bot_username = "optra_test_bot"
        cfg.save()
        TelegramLink.objects.create(user=self.boss, chat_id="111")
        TelegramLink.objects.create(user=self.admin, chat_id="222")
        TelegramLink.objects.create(user=self.user, chat_id="333")  # receptionist: must never receive
        self.sent = Sent()
        p = mock.patch.object(telegram, "send", self.sent)
        p.start()
        self.addCleanup(p.stop)

    def make_entry(self, day=None, clinic=None, extra=None):
        clinic = clinic or self.optra
        c = verified_client(self.client, self.admin)
        c.post(self.url(clinic, day or self.today), self.valid_post(clinic, extra))
        self.client.logout()
        return DailyEntry.objects.get(clinic=clinic, date=day or self.today)

    def at(self, hour, minute=0, day=None):
        return timezone.make_aware(datetime.combine(day or self.today, time(hour, minute)))


class CryptoTests(AutomationBase):
    def test_roundtrip_and_tamper(self):
        data = os.urandom(5 * 1024 * 1024 + 17)  # spans two 4 MB pieces
        enc = encrypt_bytes(data)
        self.assertNotIn(data[:100], enc)
        self.assertEqual(decrypt_bytes(enc), data)
        bad = bytearray(enc)
        bad[200] ^= 1
        with self.assertRaises(Exception):
            decrypt_bytes(bytes(bad))

    def test_secret_fields_encrypted(self):
        cfg = SystemSettings.load()
        self.assertNotIn("123:abc", cfg.telegram_token_enc)
        self.assertEqual(cfg.telegram_token, "123:abc")


class SummaryTests(AutomationBase):
    def test_summary_content(self):
        t = self.optra.roster_on(self.today).first()
        self.make_entry(extra={f"s30_{t.id}": "", f"s60_{t.id}": "", f"group_{t.id}": "", f"status_{t.id}": DayStatus.LEAVE})
        text = build_summary(self.today, [self.optra, self.dsd])
        self.assertIn("Optra Care Koramangala: Submitted", text)
        self.assertIn("Dr. Sukrit Debnath: MISSING", text)
        self.assertIn("Total collection: ₹3,751.50", text)
        self.assertIn(f"{t.name}: Leave", text)
        self.assertIn("Total sessions: 30", text)  # 5 therapists x 6
        self.assertIn("All good", text)  # note
        entry = DailyEntry.objects.get(clinic=self.optra, date=self.today)
        self.assertIn(f"Photos: {settings.SITE_URL}/entries/{entry.id}/", text)

    def test_sent_at_930_to_admins_only_and_once(self):
        self.make_entry()
        jobs.run_due(now=self.at(21, 0), out=lambda *_: None)
        self.assertEqual(self.sent.messages, [])  # too early
        jobs.run_due(now=self.at(21, 30), out=lambda *_: None)
        chats = sorted(c for c, _ in self.sent.messages)
        self.assertEqual(chats, ["111", "222"])  # never the receptionist
        jobs.run_due(now=self.at(22, 30), out=lambda *_: None)
        self.assertEqual(len(self.sent.messages), 2)  # not repeated
        self.assertIsNotNone(SummaryLog.objects.get(date=self.today).sent_at)

    def test_admin_sees_only_their_clinics(self):
        self.admin.clinics.remove(self.dsd)
        jobs.send_summary(self.today)
        admin_text = [t for c, t in self.sent.messages if c == "222"][0]
        boss_text = [t for c, t in self.sent.messages if c == "111"][0]
        self.assertNotIn("Dr. Sukrit Debnath", admin_text)
        self.assertIn("Dr. Sukrit Debnath", boss_text)

    def test_failure_retries_and_banner(self):
        def boom(*a):
            raise telegram.TelegramError("network down")
        with mock.patch.object(telegram, "send", boom):
            jobs.send_summary(self.today)
        slog = SummaryLog.objects.get(date=self.today)
        self.assertIsNone(slog.sent_at)
        self.assertIn("network down", slog.last_error)
        with mock.patch.object(jobs, "local_now", return_value=self.at(23, 0)):
            self.assertEqual(jobs.summary_problem()[0], self.today)
        jobs.send_summary(self.today)  # next run succeeds
        self.assertIsNotNone(SummaryLog.objects.get(date=self.today).sent_at)

    def test_correction_after_late_edit(self):
        jobs.send_summary(self.today)
        self.sent.messages.clear()
        self.make_entry()  # submitted after the summary went out
        jobs.send_corrections()
        self.assertTrue(any("Correction" in t for _, t in self.sent.messages))
        n = len(self.sent.messages)
        jobs.send_corrections()
        self.assertEqual(len(self.sent.messages), n)  # only once per change


class TelegramLinkTests(AutomationBase):
    def test_link_flow(self):
        TelegramLink.objects.filter(user=self.admin).delete()
        c = verified_client(self.client, self.admin)
        c.post(reverse("automation:telegram_link"), {"action": "new_code"})
        code = TelegramLink.objects.get(user=self.admin).link_code
        r = c.get(reverse("automation:telegram_link"))
        self.assertContains(r, f"https://t.me/optra_test_bot?start={code}")
        updates = [{"update_id": 5, "message": {"text": f"/start {code}", "chat": {"id": 999, "type": "private"}}}]
        with mock.patch.object(telegram, "call", return_value=updates):
            c.post(reverse("automation:telegram_link"), {"action": "check"})
        self.assertEqual(TelegramLink.objects.get(user=self.admin).chat_id, "999")
        self.assertEqual(SystemSettings.load().telegram_last_update_id, 5)

    def test_receptionist_cannot_link(self):
        c = verified_client(self.client, self.user)
        self.assertEqual(c.get(reverse("automation:telegram_link")).status_code, 403)

    def test_bad_code_rejected(self):
        updates = [{"update_id": 6, "message": {"text": "/start nope", "chat": {"id": 5, "type": "private"}}}]
        with mock.patch.object(telegram, "call", return_value=updates):
            self.assertEqual(telegram.process_updates(SystemSettings.load()), 0)
        self.assertTrue(any("not valid" in t for _, t in self.sent.messages))


@override_settings(BACKUP_LOCAL_DIR=None)
class BackupTests(AutomationBase):
    def setUp(self):
        super().setUp()
        os.environ["BACKUP_LOCAL_DIR"] = self.backup_dir
        self.addCleanup(os.environ.pop, "BACKUP_LOCAL_DIR", None)
        self.target = LocalTarget(self.backup_dir)

    def test_full_backup_replaces_old_only_after_verified(self):
        self.make_entry()
        r1 = jobs.full_backup()
        self.assertTrue(r1.ok, r1.detail)
        cfg = SystemSettings.load()
        self.assertEqual(len(self.target.list(cfg.drive_backup_folder_id, jobs.FULL_PREFIX)), 1)
        # A failed upload must leave the old backup in place.
        with mock.patch.object(LocalTarget, "upload", side_effect=StorageError("Drive full")):
            r2 = jobs.full_backup()
        self.assertFalse(r2.ok)
        files = self.target.list(cfg.drive_backup_folder_id, jobs.FULL_PREFIX)
        self.assertEqual([f["name"] for f in files], [r1.remote_name])
        self.assertTrue(any("FAILED" in t for _, t in self.sent.messages))
        # A checksum mismatch removes the bad copy and keeps the old one.
        real_upload = LocalTarget.upload

        def corrupt(self_, path, name, folder):
            res = real_upload(self_, path, name, folder)
            res["md5"] = "0" * 32
            return res
        with mock.patch.object(LocalTarget, "upload", corrupt), mock.patch.object(jobs, "local_now", return_value=timezone.localtime() + timedelta(minutes=2)):
            r3 = jobs.full_backup()
        self.assertFalse(r3.ok)
        self.assertEqual([f["name"] for f in self.target.list(cfg.drive_backup_folder_id, jobs.FULL_PREFIX)], [r1.remote_name])
        # A good new backup replaces the old one.
        with mock.patch.object(jobs, "local_now", return_value=timezone.localtime() + timedelta(minutes=5)):
            r4 = jobs.full_backup()
        self.assertTrue(r4.ok)
        names = [f["name"] for f in self.target.list(cfg.drive_backup_folder_id, jobs.FULL_PREFIX)]
        self.assertEqual(names, [r4.remote_name])

    def test_full_backup_can_be_restored(self):
        e = self.make_entry()
        rec = jobs.full_backup()
        cfg = SystemSettings.load()
        enc = self.target.download(rec.remote_id)
        plain = BytesIO()
        decrypt_stream(BytesIO(enc), plain)
        plain.seek(0)
        with tarfile.open(fileobj=plain, mode="r:gz") as tar:
            names = tar.getnames()
            self.assertIn("database.json.gz", names)
            self.assertEqual(len([n for n in names if n.startswith("media/")]), 4)
            import gzip
            db = gzip.decompress(tar.extractfile("database.json.gz").read()).decode()
        self.assertIn('"amount_paise": 125050', db)

    def test_nightly_db_keeps_last_7(self):
        for i in range(9):
            with mock.patch.object(jobs, "local_now", return_value=timezone.localtime() - timedelta(days=i)):
                self.assertTrue(jobs.nightly_db_backup().ok)
        cfg = SystemSettings.load()
        self.assertEqual(len(self.target.list(cfg.drive_db_folder_id, jobs.DB_PREFIX)), 7)

    def test_archive_then_cleanup_then_view(self):
        e = self.make_entry()
        att = e.attachments.first()
        original = att.file.read()
        att.file.close()
        # cleanup never removes an un-archived photo
        Attachment.objects.update(uploaded_at=timezone.now() - timedelta(days=100))
        self.assertEqual(jobs.cleanup_photos(), 0)
        self.assertEqual(jobs.archive_photos(), 4)
        self.assertEqual(jobs.archive_photos(), 0)  # each photo goes up once
        self.assertEqual(jobs.cleanup_photos(), 4)
        att.refresh_from_db()
        self.assertFalse(att.file)
        self.assertIsNotNone(att.removed_from_server_at)
        # still viewable, fetched from the archive
        c = verified_client(self.client, self.admin)
        r = c.get(reverse("records:attachment_file", args=[att.id]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, original)

    def test_retention_never_below_60(self):
        self.make_entry()
        jobs.archive_photos()
        cfg = SystemSettings.load()
        cfg.photo_retention_days = 10
        cfg.save()
        Attachment.objects.update(uploaded_at=timezone.now() - timedelta(days=30))
        self.assertEqual(jobs.cleanup_photos(), 0)

    def test_hourly_runner_schedules_heavy_work_at_night(self):
        self.make_entry()
        jobs.run_due(now=self.at(14, 0), out=lambda *_: None)
        self.assertFalse(BackupLog.objects.filter(kind__in=["full", "db"]).exists())
        self.assertTrue(Attachment.objects.filter(archived_at__isnull=False).exists())  # archive any time
        jobs.run_due(now=self.at(2, 0), out=lambda *_: None)
        self.assertTrue(BackupLog.objects.filter(kind="full", ok=True).exists())
        self.assertTrue(BackupLog.objects.filter(kind="db", ok=True).exists())
        jobs.run_due(now=self.at(3, 0), out=lambda *_: None)
        self.assertEqual(BackupLog.objects.filter(kind="full").count(), 1)  # not again for 15 days
        self.assertEqual(BackupLog.objects.filter(kind="db").count(), 1)


class SystemPageTests(AutomationBase):
    def test_superadmin_only(self):
        c = verified_client(self.client, self.admin)
        self.assertEqual(c.get(reverse("automation:system")).status_code, 403)
        self.client.logout()
        c = verified_client(self.client, self.boss)
        r = c.get(reverse("automation:system"))
        self.assertContains(r, "@optra_test_bot")
        self.assertContains(r, "Backups are <strong>not running yet</strong>")

    def test_set_token_checks_with_telegram(self):
        c = verified_client(self.client, self.boss)
        with mock.patch.object(telegram, "check_token", return_value="new_bot"):
            c.post(reverse("automation:system_action"), {"action": "telegram_token", "token": "999:zzz"})
        cfg = SystemSettings.load()
        self.assertEqual(cfg.telegram_bot_username, "new_bot")
        self.assertEqual(cfg.telegram_token, "999:zzz")

    def test_drive_connect_redirects_to_google_with_state(self):
        c = verified_client(self.client, self.boss)
        c.post(reverse("automation:system_action"), {"action": "drive_client", "client_id": "cid", "client_secret": "sec"})
        r = c.get(reverse("automation:drive_connect"))
        self.assertTrue(r["Location"].startswith("https://accounts.google.com/"))
        self.assertIn("drive.file", r["Location"])
        r = c.get(reverse("automation:drive_callback"), {"state": "forged", "code": "x"})
        self.assertEqual(r.status_code, 403)
