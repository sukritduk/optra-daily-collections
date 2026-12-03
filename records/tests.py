from datetime import timedelta
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice
from PIL import Image

from accounts.models import AuditLog, Role, User
from records.models import Attachment, AttachmentType, Clinic, DailyEntry, DayStatus, Therapist
from records.services import format_rupees, parse_rupees

import shutil
import tempfile

TMP_MEDIA = tempfile.mkdtemp()


def make_png(color=(200, 30, 30), size=(2400, 1600)):
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def verified_client(client, user):
    client.force_login(user)
    device = TOTPDevice.objects.create(user=user, name="t", confirmed=True)
    session = client.session
    session["otp_device_id"] = device.persistent_id
    session.save()
    return client


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class EntryTestBase(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        from django.core.management import call_command
        call_command("setup_clinics", stdout=BytesIO() and __import__("io").StringIO())
        self.optra = Clinic.objects.get(name="Optra Care Koramangala")
        self.dsd = Clinic.objects.get(name="Dr. Sukrit Debnath")
        self.user = User.objects.create_user("reception", password="x-very-long-pass-1", role=Role.USER)
        self.user.clinics.add(self.optra)
        self.admin = User.objects.create_user("manager", password="x-very-long-pass-2", role=Role.ADMIN)
        self.admin.clinics.add(self.optra, self.dsd)
        self.today = timezone.localdate()
        self.color = 0

    def new_png(self):
        self.color += 1
        return make_png(color=(self.color % 256, 10, 10))

    def valid_post(self, clinic, sessions=None):
        data = {"note": "All good"}
        for m in clinic.active_methods():
            data[f"pay_{m.id}"] = "1,250.50"
        therapists = list(clinic.roster_on(self.today)) if clinic.has_roster else []
        for t in therapists:
            data.update({f"s30_{t.id}": "3", f"s60_{t.id}": "2", f"home_{t.id}": "", f"group_{t.id}": "1"})
        if sessions:
            data.update(sessions)
        for a in clinic.active_attachment_types():
            data[f"att_{a.id}"] = SimpleUploadedFile(f"{a.id}.png", self.new_png(), content_type="image/png")
        return data

    def url(self, clinic, day):
        return reverse("records:entry_new", args=[clinic.id, day.isoformat()])


class MoneyTests(TestCase):
    def test_parse_and_format(self):
        self.assertEqual(parse_rupees("1,250.50"), (125050, None))
        self.assertEqual(parse_rupees("0"), (0, None))
        self.assertIsNotNone(parse_rupees("")[1])
        self.assertIsNotNone(parse_rupees("-5")[1])
        self.assertIsNotNone(parse_rupees("1.234")[1])
        self.assertIsNotNone(parse_rupees("abc")[1])
        self.assertEqual(format_rupees(123456750), "₹12,34,567.50")
        self.assertEqual(format_rupees(100000), "₹1,000")
        self.assertEqual(format_rupees(0), "₹0")


class AccessTests(EntryTestBase):
    def test_password_only_session_cannot_see_pages(self):
        self.client.force_login(self.user)  # password done, code not done
        r = self.client.get(reverse("records:dashboard"))
        self.assertRedirects(r, reverse("accounts:two_step"), fetch_redirect_response=False)

    def test_anonymous_redirected_to_login(self):
        r = self.client.get(reverse("records:dashboard"))
        self.assertEqual(r.status_code, 302)
        self.assertIn(reverse("accounts:login"), r["Location"])

    def test_user_cannot_open_other_clinic_form(self):
        verified_client(self.client, self.user)
        r = self.client.get(self.url(self.dsd, self.today))
        self.assertEqual(r.status_code, 403)

    def test_settings_area_superadmin_only(self):
        verified_client(self.client, self.admin)
        r = self.client.get("/settings/")
        self.assertEqual(r.status_code, 302)  # sent to sign-in, not allowed in


class DateRuleTests(EntryTestBase):
    def test_user_can_submit_today_and_up_to_4_days_back(self):
        c = verified_client(self.client, self.user)
        for back in (0, 4):
            day = self.today - timedelta(days=back)
            r = c.post(self.url(self.optra, day), self.valid_post(self.optra))
            self.assertEqual(r.status_code, 302, r.content[:2000])
            self.assertTrue(DailyEntry.objects.filter(clinic=self.optra, date=day).exists())
        self.assertFalse(DailyEntry.objects.get(date=self.today).is_late)
        self.assertTrue(DailyEntry.objects.get(date=self.today - timedelta(days=4)).is_late)

    def test_user_cannot_submit_5_days_back(self):
        c = verified_client(self.client, self.user)
        day = self.today - timedelta(days=5)
        r = c.post(self.url(self.optra, day), self.valid_post(self.optra))
        self.assertRedirects(r, reverse("records:entry_start"), fetch_redirect_response=False)
        self.assertFalse(DailyEntry.objects.exists())

    def test_nobody_can_submit_future(self):
        c = verified_client(self.client, self.admin)
        r = c.post(self.url(self.optra, self.today + timedelta(days=1)), self.valid_post(self.optra))
        self.assertFalse(DailyEntry.objects.exists())

    def test_admin_can_submit_old_dates(self):
        c = verified_client(self.client, self.admin)
        day = self.today - timedelta(days=40)
        r = c.post(self.url(self.optra, day), self.valid_post(self.optra))
        self.assertEqual(r.status_code, 302)
        self.assertTrue(DailyEntry.objects.filter(date=day).exists())

    def test_feature_switch_can_allow_user_backdating(self):
        self.user.feature_overrides = {"backdate_any": True}
        self.user.save()
        c = verified_client(self.client, self.user)
        day = self.today - timedelta(days=10)
        c.post(self.url(self.optra, day), self.valid_post(self.optra))
        self.assertTrue(DailyEntry.objects.filter(date=day).exists())


class EntryValidationTests(EntryTestBase):
    def test_successful_entry_saves_everything(self):
        c = verified_client(self.client, self.user)
        r = c.post(self.url(self.optra, self.today), self.valid_post(self.optra))
        e = DailyEntry.objects.get()
        self.assertRedirects(r, reverse("records:entry_detail", args=[e.id]), fetch_redirect_response=False)
        self.assertEqual(e.payments.count(), 3)
        self.assertEqual(e.total_paise, 3 * 125050)
        self.assertEqual(e.sessions.count(), 6)
        self.assertEqual(e.total_sessions, 6 * 6)
        self.assertEqual(e.attachments.count(), 4)
        att = e.attachments.first()
        self.assertEqual(att.content_type, "image/jpeg")
        self.assertEqual(len(att.sha256), 64)
        with Image.open(att.file.path) as img:
            self.assertLessEqual(max(img.size), 1800)  # shrunk from 2400
        self.assertTrue(AuditLog.objects.filter(action="entry_submitted").exists())

    def test_missing_attachment_blocks_submit(self):
        c = verified_client(self.client, self.user)
        data = self.valid_post(self.optra)
        first = self.optra.active_attachment_types().first()
        del data[f"att_{first.id}"]
        r = c.post(self.url(self.optra, self.today), data)
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, f"Attach the {first.name}", status_code=400)
        self.assertFalse(DailyEntry.objects.exists())

    def test_payment_screenshot_not_needed_when_that_payment_is_zero(self):
        c = verified_client(self.client, self.user)
        card = self.optra.active_methods().get(kind="card")
        pos = self.optra.active_attachment_types().get(payment_method=card)
        data = self.valid_post(self.optra)
        del data[f"att_{pos.id}"]
        # money in card but no PoS report: blocked
        r = c.post(self.url(self.optra, self.today), data)
        self.assertContains(r, f"Attach the {pos.name}", status_code=400)
        # no card money that day: PoS report not needed
        data = self.valid_post(self.optra)
        del data[f"att_{pos.id}"]
        data[f"pay_{card.id}"] = "0"
        r = c.post(self.url(self.optra, self.today), data)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(DailyEntry.objects.count(), 1)

    def test_payment_screenshots_linked_by_setup(self):
        linked = {a.name: a.payment_method.kind for a in AttachmentType.objects.exclude(payment_method=None)}
        self.assertEqual(linked, {
            "Axis Bank PoS closing (MDR) report photo": "card",
            "BharatPe UPI day-total screenshot": "upi",
            "PhonePe UPI day-total screenshot": "upi",
        })

    def test_cap_enforced_on_server(self):
        c = verified_client(self.client, self.user)
        t = self.optra.roster_on(self.today).first()
        r = c.post(self.url(self.optra, self.today), self.valid_post(self.optra, {f"s30_{t.id}": "17"}))
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "Maximum is 16", status_code=400)
        r = c.post(self.url(self.optra, self.today), self.valid_post(self.optra, {f"group_{t.id}": "5"}))
        self.assertContains(r, "Maximum is 4", status_code=400)
        r = c.post(self.url(self.optra, self.today), self.valid_post(self.optra, {f"s60_{t.id}": "1.5"}))
        self.assertContains(r, "Whole numbers only", status_code=400)
        self.assertFalse(DailyEntry.objects.exists())

    def test_zero_sessions_need_a_status(self):
        c = verified_client(self.client, self.user)
        t = self.optra.roster_on(self.today).first()
        zero = {f"s30_{t.id}": "0", f"s60_{t.id}": "", f"home_{t.id}": "", f"group_{t.id}": "0"}
        r = c.post(self.url(self.optra, self.today), self.valid_post(self.optra, zero))
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "has no sessions", status_code=400)
        zero[f"status_{t.id}"] = DayStatus.NCNS
        r = c.post(self.url(self.optra, self.today), self.valid_post(self.optra, zero))
        self.assertEqual(r.status_code, 302)
        row = DailyEntry.objects.get().sessions.get(therapist=t)
        self.assertEqual(row.status, DayStatus.NCNS)

    def test_sessions_with_leave_rejected(self):
        c = verified_client(self.client, self.user)
        t = self.optra.roster_on(self.today).first()
        r = c.post(self.url(self.optra, self.today),
                   self.valid_post(self.optra, {f"status_{t.id}": DayStatus.LEAVE}))
        self.assertEqual(r.status_code, 400)

    def test_blank_amount_rejected(self):
        c = verified_client(self.client, self.user)
        m = self.optra.active_methods().first()
        r = c.post(self.url(self.optra, self.today), self.valid_post(self.optra, {f"pay_{m.id}": ""}))
        self.assertEqual(r.status_code, 400)

    def test_fake_image_rejected(self):
        c = verified_client(self.client, self.user)
        data = self.valid_post(self.optra)
        a = self.optra.active_attachment_types().first()
        data[f"att_{a.id}"] = SimpleUploadedFile("evil.png", b"not an image at all", content_type="image/png")
        r = c.post(self.url(self.optra, self.today), data)
        self.assertEqual(r.status_code, 400)
        self.assertFalse(DailyEntry.objects.exists())

    def test_wrong_file_type_rejected(self):
        c = verified_client(self.client, self.user)
        data = self.valid_post(self.optra)
        a = self.optra.active_attachment_types().first()
        data[f"att_{a.id}"] = SimpleUploadedFile("x.exe", b"MZ....", content_type="application/octet-stream")
        r = c.post(self.url(self.optra, self.today), data)
        self.assertEqual(r.status_code, 400)

    def test_pdf_accepted(self):
        c = verified_client(self.client, self.user)
        data = self.valid_post(self.optra)
        a = self.optra.active_attachment_types().first()
        data[f"att_{a.id}"] = SimpleUploadedFile("report.pdf", b"%PDF-1.4\n%%EOF", content_type="application/pdf")
        r = c.post(self.url(self.optra, self.today), data)
        self.assertEqual(r.status_code, 302)
        self.assertTrue(Attachment.objects.filter(content_type="application/pdf").exists())

    def test_one_entry_per_clinic_per_day(self):
        c = verified_client(self.client, self.user)
        c.post(self.url(self.optra, self.today), self.valid_post(self.optra))
        r = c.post(self.url(self.optra, self.today), self.valid_post(self.optra))
        self.assertEqual(DailyEntry.objects.count(), 1)
        self.assertEqual(r.status_code, 302)  # sent to the existing entry

    def test_same_file_twice_is_flagged(self):
        c = verified_client(self.client, self.user)
        png = make_png(color=(1, 2, 3))
        a = self.optra.active_attachment_types().first()
        d1 = self.valid_post(self.optra)
        d1[f"att_{a.id}"] = SimpleUploadedFile("same.png", png, content_type="image/png")
        c.post(self.url(self.optra, self.today - timedelta(days=1)), d1)
        d2 = self.valid_post(self.optra)
        d2[f"att_{a.id}"] = SimpleUploadedFile("same.png", png, content_type="image/png")
        c.post(self.url(self.optra, self.today), d2)
        e2 = DailyEntry.objects.get(date=self.today)
        self.assertTrue(e2.has_duplicate_file)
        self.assertFalse(DailyEntry.objects.get(date=self.today - timedelta(days=1)).has_duplicate_file)
        # browser-side pre-check
        import hashlib
        r = c.get(reverse("records:check_duplicate"), {"sha256": hashlib.sha256(png).hexdigest()})
        self.assertTrue(r.json()["duplicate"])
        r = c.get(reverse("records:check_duplicate"), {"sha256": "0" * 64})
        self.assertFalse(r.json()["duplicate"])

    def test_collections_only_clinic_and_added_physio(self):
        c = verified_client(self.client, self.admin)
        r = c.get(self.url(self.dsd, self.today))
        self.assertContains(r, "Add a physio row")
        t = Therapist.objects.get(name="Dr. Sukrit")
        data = self.valid_post(self.dsd, {"extra_therapist": str(t.id), f"s60_{t.id}": "4"})
        r = c.post(self.url(self.dsd, self.today), data)
        self.assertEqual(r.status_code, 302)
        e = DailyEntry.objects.get(clinic=self.dsd)
        self.assertEqual(e.payments.count(), 2)
        self.assertEqual(e.attachments.count(), 2)
        self.assertEqual(e.sessions.get().s60, 4)

    def test_removed_therapist_leaves_form_but_keeps_history(self):
        c = verified_client(self.client, self.user)
        c.post(self.url(self.optra, self.today - timedelta(days=2)), self.valid_post(self.optra))
        t = Therapist.objects.get(name="Dr. Vignesh")
        t.active_to = self.today - timedelta(days=1)
        t.save()
        r = c.get(self.url(self.optra, self.today))
        self.assertNotContains(r, "Dr. Vignesh")
        r = c.get(reverse("records:dashboard"))
        if (self.today - timedelta(days=2)).month == self.today.month:
            self.assertContains(r, "Dr. Vignesh")
            self.assertContains(r, "inactive")


class ViewingTests(EntryTestBase):
    def _entry(self, day, user=None):
        c = verified_client(self.client, user or self.admin)
        c.post(self.url(self.optra, day), self.valid_post(self.optra))
        self.client.logout()
        return DailyEntry.objects.get(clinic=self.optra, date=day)

    def test_user_sees_only_last_30_days(self):
        recent = self._entry(self.today - timedelta(days=3))
        old = self._entry(self.today - timedelta(days=45))
        c = verified_client(self.client, self.user)
        r = c.get(reverse("records:entry_list"))
        self.assertContains(r, reverse("records:entry_detail", args=[recent.id]))
        self.assertNotContains(r, reverse("records:entry_detail", args=[old.id]))
        self.assertEqual(c.get(reverse("records:entry_detail", args=[old.id])).status_code, 404)

    def test_admin_any_range(self):
        old = self._entry(self.today - timedelta(days=45))
        c = verified_client(self.client, self.admin)
        r = c.get(reverse("records:entry_list"), {"from": (self.today - timedelta(days=60)).isoformat()})
        self.assertContains(r, reverse("records:entry_detail", args=[old.id]))

    def test_attachment_access_checked(self):
        e = self._entry(self.today)
        att = e.attachments.first()
        outsider = User.objects.create_user("other", password="x-very-long-pass-3", role=Role.USER)
        outsider.clinics.add(self.dsd)
        c = verified_client(self.client, outsider)
        self.assertEqual(c.get(reverse("records:attachment_file", args=[att.id])).status_code, 403)
        self.client.logout()
        c = verified_client(self.client, self.user)
        r = c.get(reverse("records:attachment_file", args=[att.id]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "image/jpeg")

    def test_dashboard_totals(self):
        self._entry(self.today)
        c = verified_client(self.client, self.user)
        r = c.get(reverse("records:dashboard"))
        self.assertContains(r, "₹3,751.50")  # 3 x 1,250.50
        self.assertContains(r, "Dr. Rajashri")

    def test_dashboard_today_and_yesterday_filters(self):
        self._entry(self.today)
        self._entry(self.today - timedelta(days=1))
        self._entry(self.today - timedelta(days=2))
        for user in (self.user, self.admin):
            c = verified_client(self.client, user)
            # Default stays the month view, with the quick filters on top.
            r = c.get(reverse("records:dashboard"))
            self.assertContains(r, 'class="period-tabs')
            self.assertContains(r, "?period=today")
            self.assertContains(r, "?period=yesterday")
            self.assertContains(r, 'class="on" aria-current="page">This month')
            self.assertContains(r, "up to today")
            # Today: one day only.
            r = c.get(reverse("records:dashboard"), {"period": "today"})
            self.assertContains(r, 'class="on" aria-current="page">Today')
            self.assertContains(r, f"Today, {self.today:%a} {self.today.day} {self.today:%b %Y}")
            self.assertContains(r, "₹3,751.50")
            self.assertNotContains(r, "₹7,503.00")
            self.assertContains(r, "Dr. Rajashri")
            self.assertNotContains(r, "?month=")  # month arrows only in the month view
            # Yesterday: one day only.
            y = self.today - timedelta(days=1)
            r = c.get(reverse("records:dashboard"), {"period": "yesterday"})
            self.assertContains(r, 'class="on" aria-current="page">Yesterday')
            self.assertContains(r, f"Yesterday, {y:%a} {y.day} {y:%b %Y}")
            self.assertContains(r, "₹3,751.50")
            self.assertNotContains(r, "₹7,503.00")
            # Unknown values fall back to the month view.
            r = c.get(reverse("records:dashboard"), {"period": "nonsense"})
            self.assertContains(r, 'class="on" aria-current="page">This month')
            self.client.logout()

    def test_dashboard_today_without_entry(self):
        c = verified_client(self.client, self.admin)
        r = c.get(reverse("records:dashboard"), {"period": "today"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "entry not submitted yet")
        self.assertContains(r, "No sessions recorded for this day yet.")
