"""A therapist who works at two clinics sees and reports both (bug of 4 Dec 2026:
turning on the roster for a second clinic hid the first one)."""
from datetime import timedelta

from accounts.models import Role, User
from records.models import DailyEntry, DayStatus, SessionRow, TherapistDay

from django.test import Client
from django.urls import reverse

from .tests import EntryTestBase, verified_client


class TwoClinicTherapistTests(EntryTestBase):
    def setUp(self):
        super().setUp()
        self.t1 = self.optra.roster_on(self.today).first()
        self.tuser = User.objects.create_user("vignesh", password="x-very-long-pass-3", role=Role.THERAPIST,
                                              therapist=self.t1)
        self.home = reverse("records:therapist_home")
        self.send = reverse("records:therapist_submit")
        # Like Sukrit's setup: the second clinic gets a roster and the therapist joins it.
        self.dsd.has_roster = True
        self.dsd.save()
        self.t1.clinics.add(self.dsd)
        self.rec2 = User.objects.create_user("reception2", password="x-very-long-pass-4", role=Role.USER)
        self.rec2.clinics.add(self.dsd)

    def tclient(self):
        return verified_client(Client(), self.tuser)

    def send_at(self, c, clinic, day, status="present", **counts):
        data = {"day": day.isoformat(), "status": status, "clinic": str(clinic.id)}
        data.update({k: str(v) for k, v in counts.items()})
        return c.post(self.send, data)

    def test_page_shows_both_clinics(self):
        r = self.tclient().get(self.home)
        self.assertContains(r, self.optra.name)
        self.assertContains(r, self.dsd.name)
        # One form per clinic for today and yesterday.
        self.assertContains(r, f'name="clinic" value="{self.optra.id}"', count=2)
        self.assertContains(r, f'name="clinic" value="{self.dsd.id}"', count=2)

    def test_single_clinic_page_unchanged(self):
        self.t1.clinics.remove(self.dsd)
        r = self.tclient().get(self.home)
        self.assertNotContains(r, self.dsd.name)
        self.assertContains(r, "Send today (")
        self.assertNotContains(r, " for " + self.optra.name)

    def test_one_report_per_clinic_per_day(self):
        c = self.tclient()
        self.assertEqual(self.send_at(c, self.optra, self.today, s30=3).status_code, 302)
        self.assertEqual(self.send_at(c, self.dsd, self.today, s60=2).status_code, 302)
        self.send_at(c, self.dsd, self.today, "leave")  # second send for same clinic: refused
        self.assertEqual(TherapistDay.objects.count(), 2)
        self.assertEqual(TherapistDay.objects.get(clinic=self.optra).s30, 3)
        self.assertEqual(TherapistDay.objects.get(clinic=self.dsd).status, DayStatus.PRESENT)
        r = c.get(self.home)
        self.assertContains(r, "Sent by you", count=2)

    def test_errors_show_on_the_right_clinic_form(self):
        r = self.send_at(self.tclient(), self.dsd, self.today, "present")
        self.assertEqual(r.status_code, 400)
        forms = r.context["cards"][0]["clinics"]
        self.assertEqual([bool(f["status_error"]) for f in forms], [False, True])

    def test_other_clinic_or_missing_clinic_refused(self):
        c = self.tclient()
        other = self.dsd.__class__.objects.create(name="Somewhere else", has_roster=True)
        self.send_at(c, other, self.today, s30=1)
        c.post(self.send, {"day": self.today.isoformat(), "status": "present", "s30": "1"})  # two clinics, none chosen
        self.assertEqual(TherapistDay.objects.count(), 0)

    def test_reception_row_blocks_only_its_clinic(self):
        verified_client(self.client, self.user).post(self.url(self.optra, self.today), self.valid_post(self.optra))
        c = self.tclient()
        self.send_at(c, self.optra, self.today, "leave")
        self.assertEqual(self.send_at(c, self.dsd, self.today, s30=2).status_code, 302)
        self.assertEqual(list(TherapistDay.objects.values_list("clinic", flat=True)), [self.dsd.id])

    def test_report_locks_only_its_clinic_reception_row(self):
        self.send_at(self.tclient(), self.dsd, self.today, s30=2)
        r = verified_client(self.client, self.user).get(self.url(self.optra, self.today))
        self.assertContains(r, f'name="s30_{self.t1.id}"')  # Optra reception still fills his row
        r = verified_client(Client(), self.rec2).get(self.url(self.dsd, self.today))
        self.assertNotContains(r, f'name="s30_{self.t1.id}"')
        self.assertContains(r, "Sent by therapist")

    def test_leave_merges_clinics(self):
        y = self.today - timedelta(days=1)
        c = self.tclient()
        # Present at one clinic, week-off at the other: not a week-off.
        self.send_at(c, self.optra, self.today, s30=2)
        self.send_at(c, self.dsd, self.today, "week_off")
        # Leave at one clinic, week-off (not his day) at the other: leave.
        self.send_at(c, self.optra, y, "week_off")
        self.send_at(c, self.dsd, y, "leave")
        r = c.get(self.home)
        self.assertEqual([(d["date"], d["status"]) for d in r.context["leave"]], [(y, DayStatus.LEAVE)])
        self.assertEqual(r.context["counts"]["week_off"], 0)


class UnlockTherapistReportTests(EntryTestBase):
    """Admins can remove a report a therapist sent, to fill the row themselves."""

    def setUp(self):
        super().setUp()
        self.t1 = self.optra.roster_on(self.today).first()
        self.tuser = User.objects.create_user("vignesh", password="x-very-long-pass-3", role=Role.THERAPIST,
                                              therapist=self.t1)
        verified_client(Client(), self.tuser).post(reverse("records:therapist_submit"), {
            "day": self.today.isoformat(), "status": "present", "s30": "1", "s60": "1"})
        self.rep = TherapistDay.objects.get()
        self.unlock = reverse("records:therapist_day_unlock", args=[self.rep.id])

    def test_admin_sees_button_and_unlocks(self):
        a = verified_client(self.client, self.admin)
        r = a.get(self.url(self.optra, self.today))
        self.assertContains(r, "Change this row")
        self.assertNotContains(r, f'name="s30_{self.t1.id}"')
        r = a.post(self.unlock)
        self.assertRedirects(r, self.url(self.optra, self.today))
        self.assertFalse(TherapistDay.objects.exists())
        r = a.get(self.url(self.optra, self.today))
        self.assertContains(r, f'name="s30_{self.t1.id}"')
        from accounts.models import AuditLog
        log = AuditLog.objects.get(action="therapist_day_removed")
        self.assertEqual(log.old_value["s30"], 1)

    def test_reception_cannot_unlock(self):
        c = verified_client(self.client, self.user)
        self.assertNotContains(c.get(self.url(self.optra, self.today)), "Change this row")
        self.assertEqual(c.post(self.unlock).status_code, 403)
        self.assertEqual(verified_client(Client(), self.tuser).post(self.unlock).status_code, 403)
        self.assertTrue(TherapistDay.objects.exists())

    def test_get_does_nothing(self):
        verified_client(self.client, self.admin).get(self.unlock)
        self.assertTrue(TherapistDay.objects.exists())

    def test_after_entry_sent_goes_to_edit(self):
        a = verified_client(self.client, self.admin)
        a.post(self.url(self.optra, self.today), self.valid_post(self.optra))
        entry = DailyEntry.objects.get()
        self.assertRedirects(a.post(self.unlock), reverse("records:entry_edit", args=[entry.id]))
        self.assertTrue(TherapistDay.objects.exists())
