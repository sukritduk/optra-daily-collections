import io
import os
import zipfile
from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from accounts.models import AuditLog, Role, User
from automation import jobs
from automation.models import SummaryLog
from automation.storage import LocalTarget
from automation.summary import build_summary
from automation.tests import AutomationBase
from records.tests import verified_client

from .models import Expense, ExpenseFile


class ExpenseBase(AutomationBase):
    def setUp(self):
        super().setUp()
        self.optra.expenses_enabled = True
        self.optra.save()

    def png(self, name="bill.png"):
        return SimpleUploadedFile(name, self.new_png(), content_type="image/png")

    def post(self, client, **kw):
        data = {"clinic": str(self.optra.id), "date": self.today.isoformat(), "details": "Water cans",
                "amount": "240", "mode": "cash"}
        data.update(kw)
        return client.post(reverse("expenses:new"), data)

    def add(self, user=None, **kw):
        c = verified_client(self.client, user or self.admin)
        r = self.post(c, **kw)
        self.assertEqual(r.status_code, 302, r.content[:2000])
        self.client.logout()
        return Expense.objects.latest("id")


class AddExpenseTests(ExpenseBase):
    def test_small_expense_needs_no_bill(self):
        e = self.add(self.user)
        self.assertEqual(e.amount_paise, 24000)
        self.assertEqual(e.files.count(), 0)
        self.assertEqual(e.added_on, self.today)
        self.assertEqual(e.submitted_by, self.user)
        self.assertTrue(AuditLog.objects.filter(action="expense_added").exists())

    def test_500_or_more_needs_a_bill(self):
        c = verified_client(self.client, self.user)
        for amount in ("500", "500.00", "12,000"):
            r = self.post(c, amount=amount)
            self.assertContains(r, "Attach the bill or invoice")
        self.assertFalse(Expense.objects.exists())
        r = self.post(c, amount="499.99")
        self.assertEqual(r.status_code, 302)
        r = self.post(c, amount="500", bills=[self.png()])
        self.assertEqual(r.status_code, 302)
        f = Expense.objects.latest("id").files.get()
        self.assertTrue(f.file.name.startswith("expenses/"))
        self.assertEqual(f.content_type, "image/jpeg")

    def test_up_to_three_files(self):
        c = verified_client(self.client, self.user)
        r = self.post(c, amount="900", bills=[self.png("a.png"), self.png("b.png"), self.png("c.png"), self.png("d.png")])
        self.assertContains(r, "at most 3 files")
        r = self.post(c, amount="900", bills=[self.png("a.png"), self.png("b.png"), self.png("c.png")])
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Expense.objects.get().files.count(), 3)

    def test_bad_file_rejected(self):
        c = verified_client(self.client, self.user)
        r = self.post(c, amount="900", bills=[SimpleUploadedFile("x.exe", b"MZ", content_type="application/x")])
        self.assertContains(r, "Only JPG")
        r = self.post(c, amount="900", bills=[SimpleUploadedFile("x.pdf", b"not a pdf", content_type="application/pdf")])
        self.assertContains(r, "not a real PDF")
        self.assertFalse(Expense.objects.exists())
        self.assertFalse(ExpenseFile.objects.exists())

    def test_personal_account_needs_whose(self):
        c = verified_client(self.client, self.user)
        r = self.post(c, mode="personal")
        self.assertContains(r, "Write whose personal account")
        r = self.post(c, mode="personal", paid_from="Dr. Sukrit")
        self.assertEqual(r.status_code, 302)
        e = Expense.objects.get()
        self.assertEqual(e.paid_by_label, "Personal account (Dr. Sukrit)")
        # the name is dropped for other modes
        r = self.post(c, mode="upi", paid_from="Someone")
        self.assertEqual(Expense.objects.latest("id").paid_from, "")

    def test_required_fields(self):
        c = verified_client(self.client, self.user)
        r = c.post(reverse("expenses:new"), {"clinic": str(self.optra.id), "date": self.today.isoformat()})
        for msg in ("Write what the money was paid for", "Enter the amount paid", "Choose how it was paid"):
            self.assertContains(r, msg)
        r = self.post(c, amount="0")
        self.assertContains(r, "more than ₹0")

    def test_reception_dates(self):
        c = verified_client(self.client, self.user)
        self.assertEqual(self.post(c, date=(self.today - timedelta(days=5)).isoformat()).status_code, 302)
        self.assertContains(self.post(c, date=(self.today - timedelta(days=6)).isoformat()), "can only be added by an admin")
        self.assertContains(self.post(c, date=(self.today + timedelta(days=1)).isoformat()), "cannot be in the future")
        self.assertEqual(Expense.objects.count(), 1)

    def test_admin_any_past_date(self):
        c = verified_client(self.client, self.admin)
        self.assertEqual(self.post(c, date=(self.today - timedelta(days=90)).isoformat()).status_code, 302)
        self.assertContains(self.post(c, date=(self.today + timedelta(days=1)).isoformat()), "cannot be in the future")

    def test_only_clinics_with_tracker_on(self):
        self.user.clinics.add(self.dsd)  # tracker off there
        c = verified_client(self.client, self.user)
        r = c.get(reverse("expenses:new"))
        self.assertContains(r, self.optra.name)
        self.assertNotContains(r, self.dsd.name)
        self.assertContains(self.post(c, clinic=str(self.dsd.id)), "Choose the clinic")

    def test_menu_and_page_hidden_when_tracker_off(self):
        self.optra.expenses_enabled = False
        self.optra.save()
        c = verified_client(self.client, self.user)
        r = c.get(reverse("records:dashboard"))
        self.assertNotContains(r, reverse("expenses:index"))
        r = c.get(reverse("expenses:new"))
        self.assertEqual(r.status_code, 302)
        self.optra.expenses_enabled = True
        self.optra.save()
        r = c.get(reverse("records:dashboard"))
        self.assertContains(r, reverse("expenses:index"))

    def test_does_not_need_daily_entry(self):
        from records.models import DailyEntry
        self.add(self.user)
        self.assertFalse(DailyEntry.objects.exists())

    def test_therapist_cannot_use(self):
        from records.models import Therapist
        t = Therapist.objects.filter(clinics=self.optra).first()
        tu = User.objects.create_user("physio", password="x-very-long-pass-9", role=Role.THERAPIST, therapist=t)
        c = verified_client(self.client, tu)
        self.assertEqual(c.get(reverse("expenses:index")).status_code, 403)
        self.assertEqual(c.get(reverse("expenses:new")).status_code, 403)


class ViewEditTests(ExpenseBase):
    def test_reception_sees_last_7_days_read_only(self):
        recent = self.add(self.admin, details="Recent one", date=(self.today - timedelta(days=6)).isoformat())
        old = self.add(self.admin, details="Old one", date=(self.today - timedelta(days=7)).isoformat())
        self.dsd.expenses_enabled = True
        self.dsd.save()
        other = self.add(self.admin, details="Other clinic", clinic=str(self.dsd.id))
        c = verified_client(self.client, self.user)
        r = c.get(reverse("expenses:index"))
        self.assertContains(r, "Recent one")
        self.assertNotContains(r, "Old one")
        self.assertNotContains(r, "Other clinic")
        self.assertNotContains(r, reverse("expenses:edit", args=[recent.id]))
        for e in (recent, old, other):
            self.assertEqual(c.get(reverse("expenses:edit", args=[e.id])).status_code, 403)
            self.assertEqual(c.post(reverse("expenses:delete", args=[e.id])).status_code, 403)
        self.assertEqual(c.get(reverse("expenses:bills_zip")).status_code, 403)

    def test_reception_can_open_own_clinic_bill_only(self):
        e = self.add(self.admin, amount="800", bills=[self.png()])
        f = e.files.get()
        c = verified_client(self.client, self.user)
        self.assertEqual(c.get(reverse("expenses:bill", args=[f.id])).status_code, 200)
        Expense.objects.filter(pk=e.pk).update(date=self.today - timedelta(days=10))
        self.assertEqual(c.get(reverse("expenses:bill", args=[f.id])).status_code, 403)

    def test_admin_edit_with_audit(self):
        e = self.add(self.user, amount="300")
        c = verified_client(self.client, self.admin)
        url = reverse("expenses:edit", args=[e.id])
        r = c.post(url, {"clinic": str(self.optra.id), "date": e.date.isoformat(), "details": "Water cans x2",
                         "amount": "600", "mode": "upi"})
        self.assertContains(r, "Attach the bill")  # raising it to ₹600 needs a bill
        r = c.post(url, {"clinic": str(self.optra.id), "date": e.date.isoformat(), "details": "Water cans x2",
                         "amount": "600", "mode": "upi", "bills": [self.png()]})
        self.assertEqual(r.status_code, 302)
        e.refresh_from_db()
        self.assertEqual((e.amount_paise, e.mode, e.updated_by), (60000, "upi", self.admin))
        log = AuditLog.objects.get(action="expense_edited")
        self.assertEqual(log.old_value["amount"], 300)
        self.assertEqual(log.new_value["amount"], 600)
        # removing the only bill of a ₹600 expense is refused
        f = e.files.get()
        r = c.post(url, {"clinic": str(self.optra.id), "date": e.date.isoformat(), "details": "Water cans x2",
                         "amount": "600", "mode": "upi", "remove_file": [str(f.id)]})
        self.assertContains(r, "Attach the bill")
        self.assertTrue(ExpenseFile.objects.filter(pk=f.pk).exists())

    def test_admin_delete(self):
        e = self.add(self.user, amount="800", bills=[self.png()])
        path = e.files.get().file.path
        self.assertTrue(os.path.exists(path))
        c = verified_client(self.client, self.admin)
        self.assertContains(c.get(reverse("expenses:delete", args=[e.id])), "Delete this expense?")
        r = c.post(reverse("expenses:delete", args=[e.id]))
        self.assertEqual(r.status_code, 302)
        self.assertFalse(Expense.objects.exists())
        self.assertFalse(os.path.exists(path))
        self.assertEqual(AuditLog.objects.get(action="expense_deleted").old_value["details"], "Water cans")

    def test_admin_list_and_dashboard(self):
        self.add(self.user, details="Printer ink", amount="450", mode="personal", paid_from="Dr. Sukrit")
        self.add(self.user, details="Courier", amount="120", mode="upi",
                 date=(self.today - timedelta(days=1)).isoformat())
        c = verified_client(self.client, self.admin)
        r = c.get(reverse("expenses:index") + "?period=today")
        self.assertContains(r, "Printer ink")
        self.assertNotContains(r, "Courier")
        self.assertContains(r, "Personal account")
        r = c.get(reverse("records:dashboard") + "?period=today")
        self.assertContains(r, "Printer ink")
        self.assertContains(r, "₹450 spent")
        # receptionists never see the expense block on the dashboard
        self.client.logout()
        c = verified_client(self.client, self.user)
        r = c.get(reverse("records:dashboard") + "?period=today")
        self.assertNotContains(r, "Printer ink")

    def test_dashboard_unchanged_without_tracker(self):
        self.optra.expenses_enabled = False
        self.optra.save()
        c = verified_client(self.client, self.admin)
        r = c.get(reverse("records:dashboard"))
        self.assertNotContains(r, "dash-exp")


class TelegramTests(ExpenseBase):
    def test_summary_lists_expenses(self):
        self.add(self.user, details="Water cans", amount="240", mode="cash")
        self.add(self.user, details="Printer ink", amount="450", mode="personal", paid_from="Dr. Sukrit")
        self.add(self.user, details="Courier", amount="120", mode="upi",
                 date=(self.today - timedelta(days=2)).isoformat())
        text = build_summary(self.today, [self.optra, self.dsd], expenses=True)
        self.assertIn("Expenses: ₹690", text)
        self.assertIn("Optra Care Koramangala: ₹690", text)
        self.assertIn("Cash ₹240, Personal account ₹450", text)
        self.assertIn("• Printer ink: ₹450, Personal account (Dr. Sukrit)", text)
        self.assertIn("Added today for earlier dates:", text)
        self.assertIn("Courier: ₹120, UPI", text)
        self.assertNotIn("Dr. Sukrit Debnath: no expenses", text)  # tracker off there
        self.assertNotIn("Expenses", build_summary(self.today, [self.optra, self.dsd]))

    def test_sent_to_admins_with_expenses(self):
        self.add(self.user, details="Water cans")
        jobs.send_summary(self.today)
        texts = dict(self.sent.messages)
        self.assertIn("Water cans", texts["111"])
        self.assertIn("Water cans", texts["222"])
        self.assertNotIn("333", texts)

    def test_correction_for_late_expense(self):
        jobs.send_summary(self.today)
        self.sent.messages.clear()
        jobs.send_corrections()
        self.assertEqual(self.sent.messages, [])
        self.add(self.user, details="Late water cans")
        jobs.send_corrections()
        self.assertTrue(any("Correction" in t and "Late water cans" in t for _, t in self.sent.messages))

    def test_backdated_expense_does_not_correct_old_day(self):
        y = self.today - timedelta(days=2)
        jobs.send_summary(y)
        self.sent.messages.clear()
        self.add(self.user, date=y.isoformat())
        jobs.send_corrections()
        self.assertEqual(self.sent.messages, [])  # it goes in tonight's summary instead


@override_settings(BACKUP_LOCAL_DIR=None)
class DownloadAndBackupTests(ExpenseBase):
    def setUp(self):
        super().setUp()
        os.environ["BACKUP_LOCAL_DIR"] = self.backup_dir
        self.addCleanup(os.environ.pop, "BACKUP_LOCAL_DIR", None)

    def test_excel_has_expenses_sheet(self):
        self.add(self.user, details="Printer ink", amount="450")
        c = verified_client(self.client, self.admin)
        r = c.get(reverse("records:export"), {"format": "xlsx"})
        wb = load_workbook(io.BytesIO(r.content))
        self.assertEqual(wb.sheetnames, ["Collections", "Sessions", "Expenses"])
        self.assertEqual(wb["Expenses"]["C2"].value, "Printer ink")
        self.assertEqual(wb["Expenses"]["D2"].value, 450)
        r = c.get(reverse("records:export"), {"format": "csv", "what": "expenses"})
        self.assertIn("Printer ink", r.content.decode())

    def test_excel_without_expense_access_unchanged(self):
        self.admin.feature_overrides = {"view_expenses": False}
        self.admin.save()
        c = verified_client(self.client, self.admin)
        r = c.get(reverse("records:export"), {"format": "xlsx"})
        self.assertEqual(load_workbook(io.BytesIO(r.content)).sheetnames, ["Collections", "Sessions"])

    def test_zip_has_sheet_and_bills_even_after_cleanup(self):
        e1 = self.add(self.user, details="Electricity bill", amount="3000", mode="bank", bills=[self.png(), self.png("pay.png")])
        self.add(self.user, details="Water cans", amount="240")
        self.add(self.admin, details="Old rent", amount="20000", bills=[self.png()],
                 date=(self.today - timedelta(days=40)).isoformat())
        # archive and remove from the server; the zip fetches them back
        self.assertEqual(jobs.archive_photos(), 3)
        ExpenseFile.objects.update(uploaded_at=timezone.now() - timedelta(days=100))
        self.assertEqual(jobs.cleanup_photos(), 3)
        self.assertFalse(ExpenseFile.objects.get(pk=e1.files.first().pk).file)
        c = verified_client(self.client, self.admin)
        r = c.get(reverse("expenses:bills_zip"), {"from": (self.today - timedelta(days=5)).isoformat(),
                                                  "to": self.today.isoformat()})
        self.assertEqual(r["Content-Type"], "application/zip")
        z = zipfile.ZipFile(io.BytesIO(b"".join(r.streaming_content)))
        names = z.namelist()
        self.assertIn("expenses.xlsx", names)
        bills = [n for n in names if n.startswith("Bills/")]
        self.assertEqual(len(bills), 2, names)  # the 40-day-old one is outside the dates
        self.assertTrue(all(n.startswith(f"Bills/{self.today:%Y-%m-%d}/Optra-Care-Koramangala/01-Electricity-bill-3000")
                            for n in bills), bills)
        self.assertNotIn("MISSING-FILES.txt", names)
        wb = load_workbook(io.BytesIO(z.read("expenses.xlsx")))
        self.assertEqual(wb["Expenses"].max_row, 3)
        # bill still opens from the archive
        r = c.get(reverse("expenses:bill", args=[e1.files.first().id]))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(AuditLog.objects.filter(action="export", target="zip expenses").exists())

    def test_full_backup_includes_bills(self):
        import tarfile
        from automation.crypto import decrypt_stream
        from automation.models import SystemSettings
        e = self.add(self.user, amount="800", bills=[self.png()])
        rec = jobs.full_backup()
        self.assertTrue(rec.ok, rec.detail)
        self.assertIn("1 photos", rec.detail)
        target = LocalTarget(self.backup_dir)
        cfg = SystemSettings.load()
        f = target.list(cfg.drive_backup_folder_id, jobs.FULL_PREFIX)[0]
        out = io.BytesIO()
        with open(os.path.join(self.backup_dir, f["id"]), "rb") as src:
            decrypt_stream(src, out)
        out.seek(0)
        with tarfile.open(fileobj=out, mode="r:gz") as tar:
            self.assertIn(f"media/{e.files.get().file.name}", tar.getnames())
