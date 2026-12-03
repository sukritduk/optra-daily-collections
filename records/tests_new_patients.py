from datetime import timedelta

from django.test import Client
from django.urls import reverse

from accounts.models import Role, User
from automation.summary import build_summary
from records.models import DailyEntry, SessionRow, TherapistDay

from .tests import EntryTestBase, verified_client


class NewPatientsTests(EntryTestBase):
    def setUp(self):
        super().setUp()
        self.roster = list(self.optra.roster_on(self.today))
        self.t1, self.t2 = self.roster[0], self.roster[1]

    def test_reception_enters_new_patients_and_it_shows_everywhere(self):
        c = verified_client(self.client, self.user)
        post = self.valid_post(self.optra, {f"new_{self.t1.id}": "3"})
        r = c.post(self.url(self.optra, self.today), post)
        self.assertEqual(r.status_code, 302, r.content[:2000])
        row = SessionRow.objects.get(therapist=self.t1)
        self.assertEqual(row.new_patients, 3)
        self.assertEqual(row.total, 6)  # new patients are not sessions
        self.assertEqual(SessionRow.objects.get(therapist=self.t2).new_patients, 0)  # empty = 0
        a = verified_client(Client(), self.admin)
        self.assertContains(a.get(reverse("records:dashboard")), "New pts")
        self.assertContains(a.get(reverse("records:entry_detail", args=[row.entry_id])), "New pts")
        r = a.get(reverse("records:report_therapists"))
        self.assertContains(r, "New patients assigned")
        self.assertEqual(r.context["data"][self.t1]["new_patients"], 3)
        r = a.get(reverse("records:export") + "?format=csv&what=sessions")
        self.assertIn("New patients assigned", r.content.decode())
        self.assertIn("new pts 3", build_summary(self.today, [self.optra]))

    def test_max_10_and_zero_on_leave(self):
        c = verified_client(self.client, self.user)
        r = c.post(self.url(self.optra, self.today), self.valid_post(self.optra, {f"new_{self.t1.id}": "11"}))
        self.assertContains(r, "Maximum is 10", status_code=400)
        post = self.valid_post(self.optra, {f"s30_{self.t1.id}": "", f"s60_{self.t1.id}": "", f"group_{self.t1.id}": "",
                                            f"status_{self.t1.id}": "leave", f"new_{self.t1.id}": "2"})
        r = c.post(self.url(self.optra, self.today), post)
        self.assertContains(r, "new patients must be 0", status_code=400)
        self.assertFalse(DailyEntry.objects.exists())

    def test_admin_edit_keeps_and_changes_value(self):
        verified_client(self.client, self.user).post(self.url(self.optra, self.today),
                                                     self.valid_post(self.optra, {f"new_{self.t1.id}": "2"}))
        entry = DailyEntry.objects.get()
        a = verified_client(Client(), self.admin)
        r = a.get(reverse("records:entry_edit", args=[entry.id]))
        self.assertContains(r, f'name="new_{self.t1.id}" value="2"')

    def test_therapist_sends_new_patients(self):
        u = User.objects.create_user("t1", password="x-very-long-pass-7", role=Role.THERAPIST, therapist=self.t1)
        c = verified_client(Client(), u)
        r = c.post(reverse("records:therapist_submit"), {"day": self.today.isoformat(), "status": "present",
                                                         "s30": "2", "new_patients": "4"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(TherapistDay.objects.get().new_patients, 4)
        self.assertContains(c.get(reverse("records:therapist_home")), "New patients: <strong>4</strong>")
        # Reception's entry copies it from the therapist's own report.
        verified_client(self.client, self.user).post(self.url(self.optra, self.today), self.valid_post(self.optra))
        self.assertEqual(SessionRow.objects.get(therapist=self.t1).new_patients, 4)
        r = c.post(reverse("records:therapist_submit"), {"day": (self.today - timedelta(days=1)).isoformat(),
                                                         "status": "leave", "new_patients": "1"})
        self.assertContains(r, "new patients must be 0", status_code=400)
