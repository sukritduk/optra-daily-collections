"""The invoice screenshot is only needed on a day with a collection or a session."""
from records.models import DailyEntry

from .tests import EntryTestBase, verified_client


class InvoiceOnlyOnBusyDaysTests(EntryTestBase):
    def invoice(self, clinic):
        return clinic.active_attachment_types().get(name__icontains="invoice")

    def zero_money(self, clinic, data):
        for m in clinic.active_methods():
            data[f"pay_{m.id}"] = "0"
        return data

    def test_setup_marks_only_invoice_types(self):
        for clinic in (self.optra, self.dsd):
            flagged = [a.name for a in clinic.active_attachment_types() if a.only_on_busy_days]
            self.assertEqual(flagged, ["Invoice app screenshot"])

    def test_zero_day_without_invoice_is_accepted(self):
        c = verified_client(self.client, self.admin)
        data = self.zero_money(self.dsd, self.valid_post(self.dsd))
        for a in self.dsd.active_attachment_types():
            del data[f"att_{a.id}"]
        r = c.post(self.url(self.dsd, self.today), data)
        self.assertEqual(r.status_code, 302, r.content[:3000])
        self.assertEqual(DailyEntry.objects.get().attachments.count(), 0)

    def test_any_collection_needs_invoice(self):
        c = verified_client(self.client, self.admin)
        data = self.zero_money(self.dsd, self.valid_post(self.dsd))
        cash = self.dsd.active_methods().get(kind="cash")
        data[f"pay_{cash.id}"] = "500"
        del data[f"att_{self.invoice(self.dsd).id}"]
        r = c.post(self.url(self.dsd, self.today), data)
        self.assertContains(r, "Attach the Invoice app screenshot", status_code=400)
        self.assertFalse(DailyEntry.objects.exists())

    def test_sessions_without_money_still_need_invoice(self):
        c = verified_client(self.client, self.user)
        data = self.zero_money(self.optra, self.valid_post(self.optra))
        del data[f"att_{self.invoice(self.optra).id}"]
        r = c.post(self.url(self.optra, self.today), data)
        self.assertContains(r, "Attach the Invoice app screenshot", status_code=400)

    def test_optra_zero_day_skips_invoice_but_keeps_session_sheet(self):
        c = verified_client(self.client, self.user)
        leave = {}
        for t in self.optra.roster_on(self.today):
            leave.update({f"s30_{t.id}": "", f"s60_{t.id}": "", f"group_{t.id}": "", f"status_{t.id}": "leave"})
        data = self.zero_money(self.optra, self.valid_post(self.optra, leave))
        sheet = self.optra.active_attachment_types().get(name__icontains="session")
        del data[f"att_{self.invoice(self.optra).id}"]
        del data[f"att_{sheet.id}"]
        r = c.post(self.url(self.optra, self.today), data)
        self.assertContains(r, "Attach the Session count sheet", status_code=400)
        self.assertNotContains(r, "Attach the Invoice app screenshot", status_code=400)
        data = self.zero_money(self.optra, self.valid_post(self.optra, leave))
        del data[f"att_{self.invoice(self.optra).id}"]
        r = c.post(self.url(self.optra, self.today), data)
        self.assertEqual(r.status_code, 302, r.content[:3000])

    def test_form_marks_invoice_box(self):
        c = verified_client(self.client, self.admin)
        r = c.get(self.url(self.dsd, self.today))
        self.assertContains(r, 'data-busy="1"')
        self.assertContains(r, "not needed: no collection or sessions today")
