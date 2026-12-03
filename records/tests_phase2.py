from datetime import timedelta
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from openpyxl import load_workbook

from accounts.models import AuditLog, Role, User
from records.models import Attachment, DailyEntry, DayStatus, Therapist
from records.tests import EntryTestBase, verified_client


class AdminToolsBase(EntryTestBase):
    def make_entry(self, day=None, clinic=None):
        clinic = clinic or self.optra
        day = day or self.today
        c = verified_client(self.client, self.admin)
        c.post(self.url(clinic, day), self.valid_post(clinic))
        return DailyEntry.objects.get(clinic=clinic, date=day)


class EditDeleteTests(AdminToolsBase):
    def test_user_cannot_edit_or_delete(self):
        e = self.make_entry()
        self.client.logout()
        c = verified_client(self.client, self.user)
        self.assertEqual(c.get(reverse("records:entry_edit", args=[e.id])).status_code, 403)
        self.assertEqual(c.post(reverse("records:entry_delete", args=[e.id]), {"confirm": "yes"}).status_code, 403)
        self.assertTrue(DailyEntry.objects.filter(pk=e.pk).exists())

    def test_admin_edit_logs_old_and_new(self):
        e = self.make_entry()
        cash = e.payments.get(method__name="Cash")
        r = self.client.get(reverse("records:entry_edit", args=[e.id]))
        self.assertContains(r, 'value="1250.50"')
        from records.manage_views import _initial_from_entry
        data = _initial_from_entry(e)
        data[f"pay_{cash.method_id}"] = "999"
        r = self.client.post(reverse("records:entry_edit", args=[e.id]), data)
        self.assertEqual(r.status_code, 302, getattr(r, "content", b"")[:3000])
        cash.refresh_from_db()
        self.assertEqual(cash.amount_paise, 99900)
        log = AuditLog.objects.get(action="entry_edited")
        self.assertEqual(log.old_value["payments"]["Cash"], 125050)
        self.assertEqual(log.new_value["payments"]["Cash"], 99900)
        self.assertEqual(e.attachments.count(), 4)  # kept

    def test_edit_cannot_remove_last_required_attachment(self):
        e = self.make_entry()
        from records.manage_views import _initial_from_entry
        data = _initial_from_entry(e)
        att = e.attachments.first()
        data["remove_att"] = [str(att.id)]
        r = self.client.post(reverse("records:entry_edit", args=[e.id]), data)
        self.assertEqual(r.status_code, 400)
        self.assertTrue(Attachment.objects.filter(pk=att.pk).exists())
        # replacing it works
        data[f"att_{att.type_id}"] = SimpleUploadedFile("new.png", self.new_png(), content_type="image/png")
        r = self.client.post(reverse("records:entry_edit", args=[e.id]), data)
        self.assertEqual(r.status_code, 302)
        self.assertFalse(Attachment.objects.filter(pk=att.pk).exists())
        self.assertEqual(e.attachments.count(), 4)

    def test_edit_clears_checked_mark(self):
        e = self.make_entry()
        self.client.post(reverse("records:entry_check", args=[e.id]), {"note": "ok"})
        e.refresh_from_db()
        self.assertIsNotNone(e.checked_at)
        from records.manage_views import _initial_from_entry
        data = _initial_from_entry(e)
        data["note"] = "changed"
        self.client.post(reverse("records:entry_edit", args=[e.id]), data)
        e.refresh_from_db()
        self.assertIsNone(e.checked_at)

    def test_delete_needs_confirm_and_is_logged(self):
        e = self.make_entry()
        self.client.post(reverse("records:entry_delete", args=[e.id]), {})
        self.assertTrue(DailyEntry.objects.filter(pk=e.pk).exists())
        self.client.post(reverse("records:entry_delete", args=[e.id]), {"confirm": "yes"})
        self.assertFalse(DailyEntry.objects.filter(pk=e.pk).exists())
        log = AuditLog.objects.get(action="entry_deleted")
        self.assertEqual(log.old_value["payments"]["Cash"], 125050)

    def test_admin_cannot_touch_unassigned_clinic(self):
        other = User.objects.create_user("admin2", password="x-very-long-pass-9", role=Role.ADMIN)
        other.clinics.add(self.dsd)
        e = self.make_entry()
        self.client.logout()
        c = verified_client(self.client, other)
        self.assertEqual(c.get(reverse("records:entry_edit", args=[e.id])).status_code, 403)


class CheckedTests(AdminToolsBase):
    def test_check_and_unchecked_list(self):
        e = self.make_entry()
        r = self.client.get(reverse("records:unchecked"))
        self.assertContains(r, reverse("records:entry_detail", args=[e.id]))
        self.client.post(reverse("records:entry_check", args=[e.id]), {"note": "matches"})
        r = self.client.get(reverse("records:unchecked"))
        self.assertContains(r, "All caught up")
        e.refresh_from_db()
        self.assertEqual(e.checked_by, self.admin)
        self.client.post(reverse("records:entry_check", args=[e.id]), {"undo": "1"})
        e.refresh_from_db()
        self.assertIsNone(e.checked_at)


class TherapistTests(AdminToolsBase):
    def test_add_remove_restore(self):
        c = verified_client(self.client, self.admin)
        c.post(reverse("records:therapists"), {"action": "add", "name": "Dr. New", "clinics": [self.optra.id],
                                                "active_from": self.today.isoformat()})
        t = Therapist.objects.get(name="Dr. New")
        self.assertIn(t, self.optra.roster_on(self.today))
        c.post(reverse("records:therapists"), {"action": "remove", "id": t.id,
                                                "active_to": (self.today - timedelta(days=1)).isoformat()})
        self.assertNotIn(t, self.optra.roster_on(self.today))
        c.post(reverse("records:therapists"), {"action": "restore", "id": t.id})
        self.assertIn(t, self.optra.roster_on(self.today))
        self.assertEqual(AuditLog.objects.filter(action__startswith="therapist_").count(), 3)

    def test_user_cannot_manage(self):
        c = verified_client(self.client, self.user)
        self.assertEqual(c.get(reverse("records:therapists")).status_code, 403)
        self.assertEqual(c.post(reverse("records:therapists"), {"action": "up", "id": 1}).status_code, 403)

    def test_reorder_moves_name_on_form_and_dashboard(self):
        c = verified_client(self.client, self.admin)
        names = [t.name for t in self.optra.roster_on(self.today)]
        last = Therapist.objects.get(name=names[-1])
        for _ in range(len(names) - 1):
            c.post(reverse("records:therapists"), {"action": "up", "id": last.id})
        new = [t.name for t in self.optra.roster_on(self.today)]
        self.assertEqual(new, [names[-1]] + names[:-1])
        # moving the first one up again changes nothing
        c.post(reverse("records:therapists"), {"action": "up", "id": last.id})
        self.assertEqual([t.name for t in self.optra.roster_on(self.today)], new)
        c.post(reverse("records:therapists"), {"action": "down", "id": last.id})
        self.assertEqual([t.name for t in self.optra.roster_on(self.today)], [names[0], names[-1]] + names[1:-1])
        page = c.get(self.url(self.optra, self.today)).content.decode()
        positions = [page.index(f'data-name="{n}"') for n in [names[0], names[-1]] + names[1:-1]]
        self.assertEqual(positions, sorted(positions))
        self.make_entry()
        dash = c.get(reverse("records:dashboard")).content.decode()
        positions = [dash.index(f"<td>{n}") for n in [names[0], names[-1]] + names[1:-1]]
        self.assertEqual(positions, sorted(positions))
        self.assertTrue(AuditLog.objects.filter(action="therapist_reordered").exists())


class ReportExportTests(AdminToolsBase):
    def test_reports(self):
        self.make_entry(self.today - timedelta(days=1))
        t = self.optra.roster_on(self.today).first()
        c = self.client
        c.post(self.url(self.optra, self.today), self.valid_post(self.optra, {
            f"s30_{t.id}": "", f"s60_{t.id}": "", f"group_{t.id}": "", f"status_{t.id}": DayStatus.WEEK_OFF}))
        r = c.get(reverse("records:report_therapists"))
        self.assertContains(r, t.name)
        self.assertEqual(r.context["data"][t]["week_off"], 1)
        self.assertEqual(r.context["data"][t]["s30"], 3)
        r = c.get(reverse("records:report_leave"), {"from": (self.today - timedelta(days=5)).isoformat()})
        self.assertEqual(r.context["data"][t]["week_off"], 1)

    def test_excel_and_csv(self):
        e = self.make_entry()
        e.note = "=HYPERLINK(\"evil\")"
        e.save()
        r = self.client.get(reverse("records:export"), {"format": "xlsx"})
        self.assertEqual(r.status_code, 200)
        wb = load_workbook(BytesIO(r.content))
        ws = wb["Collections"]
        header = [c.value for c in ws[1]]
        self.assertIn("Cash", header)
        row = [c.value for c in ws[2]]
        self.assertEqual(row[header.index("Total")], 3751.5)
        self.assertTrue(row[header.index("Note")].startswith("'="))
        self.assertEqual(wb["Sessions"].max_row, 7)
        r = self.client.get(reverse("records:export"), {"format": "csv", "what": "sessions"})
        self.assertIn("Dr. Rajashri", r.content.decode("utf-8-sig"))
        self.assertTrue(AuditLog.objects.filter(action="export").count() == 2)

    def test_export_limited_to_own_clinics(self):
        self.make_entry(clinic=self.dsd)
        self.client.logout()
        a = User.objects.create_user("optra_admin", password="x-very-long-pass-8", role=Role.ADMIN)
        a.clinics.add(self.optra)
        c = verified_client(self.client, a)
        r = c.get(reverse("records:export"), {"format": "csv", "clinic": str(self.dsd.id)})
        self.assertNotIn("Dr. Sukrit Debnath", r.content.decode("utf-8-sig"))

    def test_user_cannot_export(self):
        c = verified_client(self.client, self.user)
        self.assertEqual(c.get(reverse("records:export"), {"format": "csv"}).status_code, 403)


class UserManagementTests(AdminToolsBase):
    def setUp(self):
        super().setUp()
        self.boss = User.objects.create_user("sukrit", password="x-very-long-pass-0", role=Role.SUPERADMIN)

    def test_superadmin_creates_user_with_temp_password(self):
        c = verified_client(self.client, self.boss)
        r = c.post(reverse("accounts:user_new"), {"username": "priya", "first_name": "Priya", "role": "user",
                                                  "clinics": [self.optra.id]})
        self.assertContains(r, "Temporary password")
        u = User.objects.get(username="priya")
        self.assertTrue(u.must_change_password)
        self.assertTrue(u.check_password(r.context["password"]))
        self.assertTrue(AuditLog.objects.filter(action="user_created").exists())

    def test_must_change_password_before_anything(self):
        self.user.must_change_password = True
        self.user.save()
        c = verified_client(self.client, self.user)
        r = c.get(reverse("records:dashboard"))
        self.assertRedirects(r, reverse("accounts:password_change"), fetch_redirect_response=False)

    def test_feature_switch(self):
        c = verified_client(self.client, self.boss)
        c.post(reverse("accounts:user_edit", args=[self.user.id]), {
            "role": "user", "clinics": [self.optra.id], "is_active": "on", "feat_export": "on"})
        self.user.refresh_from_db()
        self.assertTrue(self.user.has_feature("export"))

    def test_admin_manage_users_can_be_switched_off(self):
        self.admin.feature_overrides = {"manage_users": False}
        self.admin.save()
        c = verified_client(self.client, self.admin)
        self.assertEqual(c.get(reverse("accounts:users")).status_code, 403)

    def test_admin_only_makes_receptionists(self):
        c = verified_client(self.client, self.admin)
        r = c.post(reverse("accounts:user_new"), {"username": "boss2", "role": "admin", "clinics": [self.optra.id]})
        self.assertEqual(r.status_code, 403)
        r = c.get(reverse("accounts:users"))
        self.assertNotContains(r, "sukrit")
        # cannot reset two-step
        c.post(reverse("accounts:user_action", args=[self.user.id]), {"action": "reset_two_step"})
        self.assertFalse(AuditLog.objects.filter(action="two_step_reset").exists())
        r = c.post(reverse("accounts:user_new"), {"username": "priya", "role": "user", "clinics": [self.optra.id]})
        self.assertContains(r, "Temporary password")

    def test_superadmin_not_editable(self):
        c = verified_client(self.client, self.boss)
        self.assertEqual(c.get(reverse("accounts:user_edit", args=[self.boss.id])).status_code, 404)

    def test_reset_two_step_and_unlock(self):
        from django_otp.plugins.otp_totp.models import TOTPDevice
        TOTPDevice.objects.create(user=self.user, name="x", confirmed=True)
        self.user.locked_until = __import__("django.utils.timezone").utils.timezone.now() + timedelta(minutes=10)
        self.user.save()
        c = verified_client(self.client, self.boss)
        c.post(reverse("accounts:user_action", args=[self.user.id]), {"action": "reset_two_step"})
        self.assertFalse(TOTPDevice.objects.filter(user=self.user).exists())
        c.post(reverse("accounts:user_action", args=[self.user.id]), {"action": "unlock"})
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_locked())

    def test_deactivate_keeps_history(self):
        e = self.make_entry()
        self.client.logout()
        c = verified_client(self.client, self.boss)
        c.post(reverse("accounts:user_edit", args=[self.admin.id]), {"role": "admin", "clinics": [self.optra.id]})
        self.admin.refresh_from_db()
        self.assertFalse(self.admin.is_active)
        e.refresh_from_db()
        self.assertEqual(e.submitted_by, self.admin)


class HalfDayAndCapTests(AdminToolsBase):
    def test_home_cap_is_5(self):
        c = verified_client(self.client, self.user)
        t = self.optra.roster_on(self.today).first()
        r = c.post(self.url(self.optra, self.today), self.valid_post(self.optra, {f"home_{t.id}": "6"}))
        self.assertContains(r, "Maximum is 5", status_code=400)

    def test_half_day_with_sessions(self):
        c = verified_client(self.client, self.user)
        t = self.optra.roster_on(self.today).first()
        r = c.post(self.url(self.optra, self.today), self.valid_post(self.optra, {f"half_{t.id}": "on"}))
        self.assertEqual(r.status_code, 302)
        row = DailyEntry.objects.get().sessions.get(therapist=t)
        self.assertEqual(row.status, DayStatus.HALF_DAY)
        self.assertEqual(row.s30, 3)
        self.client.logout()
        c = verified_client(self.client, self.admin)
        r = c.get(reverse("records:report_leave"), {"from": (self.today - timedelta(days=3)).isoformat()})
        self.assertEqual(r.context["data"][t]["half_day"], 1)

    def test_dsd_has_no_session_sheet(self):
        names = list(self.dsd.active_attachment_types().values_list("name", flat=True))
        self.assertNotIn("Session count sheet", names)
