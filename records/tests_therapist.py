from datetime import timedelta

from django.urls import reverse

from accounts.models import Role, User
from records.models import DailyEntry, DayStatus, SessionRow, TherapistDay

from .tests import EntryTestBase, verified_client


class TherapistLoginTests(EntryTestBase):
    def setUp(self):
        super().setUp()
        self.roster = list(self.optra.roster_on(self.today))
        self.t1, self.t2 = self.roster[0], self.roster[1]
        self.tuser = User.objects.create_user("rajashri", password="x-very-long-pass-3", role=Role.THERAPIST,
                                              therapist=self.t1)
        self.home = reverse("records:therapist_home")
        self.send = reverse("records:therapist_submit")

    def tclient(self):
        from django.test import Client
        return verified_client(Client(), self.tuser)

    def send_day(self, c, day, status="present", **counts):
        data = {"day": day.isoformat(), "status": status}
        data.update({k: str(v) for k, v in counts.items()})
        return c.post(self.send, data)

    # --- what a therapist can see --------------------------------------------
    def test_therapist_sees_only_own_page(self):
        c = self.tclient()
        r = c.get(reverse("records:dashboard"))
        self.assertRedirects(r, self.home)
        r = c.get(self.home)
        self.assertContains(r, self.t1.name)
        self.assertNotContains(r, self.t2.name)
        self.assertNotContains(r, "₹")
        for name in ("entry_start", "entry_list", "unchecked", "therapists", "export", "report_leave"):
            self.assertEqual(c.get(reverse(f"records:{name}")).status_code, 403, name)
        self.assertEqual(c.get(self.url(self.optra, self.today)).status_code, 403)
        self.assertEqual(c.get(reverse("accounts:users")).status_code, 403)

    def test_therapist_cannot_open_entry_or_files(self):
        verified_client(self.client, self.user).post(self.url(self.optra, self.today), self.valid_post(self.optra))
        entry = DailyEntry.objects.get()
        c = self.tclient()
        self.assertEqual(c.get(reverse("records:entry_detail", args=[entry.id])).status_code, 403)
        att = entry.attachments.first()
        self.assertIn(c.get(reverse("records:attachment_file", args=[att.id])).status_code, (403, 404))

    def test_feature_switches_cannot_widen_a_therapist(self):
        self.tuser.feature_overrides = {"view_dashboard": True, "export": True}
        self.tuser.save()
        self.assertFalse(self.tuser.has_feature("view_dashboard"))
        self.assertFalse(self.tuser.has_feature("export"))
        self.assertFalse(self.user.has_feature("therapist_self"))
        self.assertFalse(self.admin.has_feature("therapist_self"))

    # --- sending a day ---------------------------------------------------------
    def test_send_today_and_yesterday_only(self):
        c = self.tclient()
        self.assertEqual(self.send_day(c, self.today, s30=3, s60=2).status_code, 302)
        self.assertEqual(self.send_day(c, self.today - timedelta(days=1), "half_day", s30=1).status_code, 302)
        self.send_day(c, self.today - timedelta(days=2), "leave")
        self.send_day(c, self.today + timedelta(days=1), "leave")
        self.assertEqual(TherapistDay.objects.count(), 2)
        d = TherapistDay.objects.get(date=self.today)
        self.assertEqual((d.s30, d.s60, d.status), (3, 2, DayStatus.PRESENT))

    def test_no_second_send_for_same_day(self):
        c = self.tclient()
        self.send_day(c, self.today, s30=3)
        self.send_day(c, self.today, "leave")
        self.assertEqual(TherapistDay.objects.get().status, DayStatus.PRESENT)

    def test_validation(self):
        c = self.tclient()
        self.assertEqual(self.send_day(c, self.today, "present").status_code, 400)  # no sessions
        self.assertEqual(self.send_day(c, self.today, "leave", s30=2).status_code, 400)
        self.assertEqual(self.send_day(c, self.today, "ncns").status_code, 400)  # reception only
        self.assertEqual(self.send_day(c, self.today, "present", s30=99).status_code, 400)  # over cap
        self.assertEqual(TherapistDay.objects.count(), 0)
        self.assertEqual(self.send_day(c, self.today, "no_patients").status_code, 302)

    # --- reception form --------------------------------------------------------
    def test_reception_form_locks_sent_rows(self):
        self.send_day(self.tclient(), self.today, "half_day", s30=2)
        c = verified_client(self.client, self.user)
        r = c.get(self.url(self.optra, self.today))
        self.assertContains(r, "Sent by therapist")
        self.assertNotContains(r, f'name="s30_{self.t1.id}"')
        self.assertContains(r, f'name="s30_{self.t2.id}"')
        # Reception tries to overwrite the therapist's row: ignored.
        post = self.valid_post(self.optra, {f"s30_{self.t1.id}": "9"})
        r = c.post(self.url(self.optra, self.today), post)
        self.assertEqual(r.status_code, 302)
        row = SessionRow.objects.get(therapist=self.t1)
        self.assertEqual((row.s30, row.s60, row.status, row.from_therapist), (2, 0, DayStatus.HALF_DAY, True))
        self.assertFalse(SessionRow.objects.get(therapist=self.t2).from_therapist)

    def test_reception_row_blocks_therapist(self):
        verified_client(self.client, self.user).post(self.url(self.optra, self.today), self.valid_post(self.optra))
        c = self.tclient()
        self.send_day(c, self.today, "leave")
        self.assertEqual(TherapistDay.objects.count(), 0)
        self.assertEqual(SessionRow.objects.get(therapist=self.t1).status, DayStatus.PRESENT)
        self.assertContains(c.get(self.home), "Recorded by reception")

    def test_dashboard_shows_sent_days_before_entry(self):
        self.send_day(self.tclient(), self.today, s30=4, home=1)
        r = verified_client(self.client, self.user).get(reverse("records:dashboard"))
        self.assertContains(r, "Therapists today")
        self.assertContains(r, "5 sessions")
        row = r.context["summaries"][0]["therapists"][self.t1]
        self.assertEqual((row["s30"], row["home"], row["total"]), (4, 1, 5))

    # --- leave summary ---------------------------------------------------------
    def test_leave_summary_last_60_days(self):
        self.send_day(self.tclient(), self.today - timedelta(days=1), "leave")
        self.send_day(self.tclient(), self.today, "half_day", s60=1)
        # Older days come from reception entries (an admin can enter any date).
        a = verified_client(self.client, self.admin)
        for back, status in ((10, "week_off"), (59, "leave"), (60, "leave")):
            day = self.today - timedelta(days=back)
            a.post(self.url(self.optra, day), self.valid_post(self.optra, {
                f"s30_{self.t1.id}": "", f"s60_{self.t1.id}": "", f"group_{self.t1.id}": "",
                f"status_{self.t1.id}": status}))
        r = self.tclient().get(self.home)
        self.assertEqual(r.context["counts"]["leave"], 2)  # day 60 is outside the window
        self.assertEqual(r.context["counts"]["half_day"], 1)
        self.assertEqual(r.context["counts"]["week_off"], 1)
        self.assertContains(r, "2.5 days")


class TherapistPeopleTests(EntryTestBase):
    def test_admin_creates_therapist_login(self):
        t = self.optra.roster_on(self.today).first()
        c = verified_client(self.client, self.admin)
        r = c.post(reverse("accounts:user_new"), {"username": "karthik", "role": "therapist", "therapist": t.id,
                                                  "first_name": "Karthik"})
        self.assertEqual(r.status_code, 200)
        u = User.objects.get(username="karthik")
        self.assertEqual((u.role, u.therapist), (Role.THERAPIST, t))
        self.assertEqual(u.clinics.count(), 0)
        # Same therapist can't get a second login.
        r = c.post(reverse("accounts:user_new"), {"username": "karthik2", "role": "therapist", "therapist": t.id})
        self.assertFalse(User.objects.filter(username="karthik2").exists())
        self.assertContains(c.get(reverse("records:therapists")), "karthik")


class ClinicSettingsTests(EntryTestBase):
    def test_photo_rows_only_offer_own_clinic_methods(self):
        from django.core.exceptions import ValidationError
        from records.models import AttachmentType, Clinic, PaymentMethod
        boss = User.objects.create_user("sukrit", password="x-very-long-pass-0", role=Role.SUPERADMIN)
        c = verified_client(self.client, boss)
        new = Clinic.objects.create(name="New Clinic")
        mine = PaymentMethod.objects.create(clinic=new, name="UPI (Paytm)", kind="upi")
        other = self.optra.active_methods().first()
        r = c.get(reverse("admin:records_clinic_change", args=[new.id]))
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn(f'value="{mine.id}"', html)
        self.assertNotIn(f'<option value="{other.id}"', html)
        r = c.get(reverse("admin:records_clinic_add"))
        self.assertNotIn(f'<option value="{other.id}"', r.content.decode())
        bad = AttachmentType(clinic=new, name="x", payment_method=other)
        with self.assertRaises(ValidationError):
            bad.full_clean()
