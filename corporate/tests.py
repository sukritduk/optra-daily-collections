from datetime import timedelta

from django.test import Client
from django.urls import reverse

from accounts.models import AuditLog, Role, User
from automation.summary import build_summary
from corporate.models import Corporate, CorporateField, CorporateLog
from records.models import Therapist
from records.tests import EntryTestBase, verified_client


class CorporateTestBase(EntryTestBase):
    def setUp(self):
        super().setUp()
        self.corp = Corporate.objects.create(name="DTICI", visit_days=str(self.today.weekday()))
        self.corp.created_at = self.corp.created_at - timedelta(days=30)
        self.corp.save()
        self.corp.add_default_fields()
        self.physio = Therapist.objects.create(name="Dr. Corp")  # corporate-only, no clinic
        self.corp.physios.add(self.physio)
        self.puser = User.objects.create_user("corp", password="x-very-long-pass-9", role=Role.THERAPIST,
                                              therapist=self.physio)
        self.home = reverse("records:therapist_home")
        self.send = reverse("corporate:physio_send")

    def pclient(self):
        return verified_client(Client(), self.puser)

    def field(self, label):
        return self.corp.fields.get(label=label)

    def sample_post(self, day=None, **extra):
        data = {"corporate": self.corp.id, "day": (day or self.today).isoformat(), "visited": "yes",
                f"f_{self.field('New request').id}": "0",
                f"f_{self.field('Scheduled').id}": "1",
                f"f_{self.field('Floor assessment').id}": "1",
                f"f_{self.field('Floor visit').id}": "NXT 2C- 2 ,3, 4, 5",
                f"f_{self.field('Floor ergo talk').id}": "12"}
        data.update(extra)
        return data


class PhysioTests(CorporateTestBase):
    def test_roster_day_shows_boxes_and_send_works(self):
        c = self.pclient()
        r = c.get(self.home)
        self.assertContains(r, "Send DTICI log")
        self.assertContains(r, "Floor ergo talk")
        self.assertNotContains(r, "My leave")  # no clinic, so no clinic cards
        r = c.post(self.send, self.sample_post())
        self.assertRedirects(r, self.home)
        log = CorporateLog.objects.get()
        self.assertEqual(log.value_for(self.field("Floor ergo talk")), 12)
        self.assertEqual(log.value_for(self.field("Physio assessment")), 0)  # empty counts as 0
        self.assertEqual(log.value_for(self.field("Floor visit")), "NXT 2C- 2 ,3, 4, 5")
        self.assertTrue(AuditLog.objects.filter(action="corporate_log_sent").exists())
        r = c.get(self.home)
        self.assertNotContains(r, f"Send DTICI log ({self.today:%-d %b})")
        self.assertContains(r, "NXT 2C- 2 ,3, 4, 5")
        self.assertContains(r, "<dt>New request</dt><dd>0</dd>", html=False)

    def test_only_one_send_and_only_today_or_yesterday(self):
        c = self.pclient()
        c.post(self.send, self.sample_post())
        c.post(self.send, self.sample_post(**{f"f_{self.field('Scheduled').id}": "9"}))
        self.assertEqual(CorporateLog.objects.get().value_for(self.field("Scheduled")), 1)
        c.post(self.send, self.sample_post(day=self.today - timedelta(days=2)))
        c.post(self.send, self.sample_post(day=self.today + timedelta(days=1)))
        self.assertEqual(CorporateLog.objects.count(), 1)

    def test_bad_number_and_missing_reason(self):
        c = self.pclient()
        r = c.post(self.send, self.sample_post(**{f"f_{self.field('Scheduled').id}": "-1"}))
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "whole number", status_code=400)
        r = c.post(self.send, {"corporate": self.corp.id, "day": self.today.isoformat(), "visited": "no"})
        self.assertContains(r, "why the visit did not happen", status_code=400)
        self.assertFalse(CorporateLog.objects.exists())
        c.post(self.send, {"corporate": self.corp.id, "day": self.today.isoformat(), "visited": "no", "note": "Office closed"})
        log = CorporateLog.objects.get()
        self.assertFalse(log.visited)
        self.assertEqual(log.value_for(self.field("Scheduled")), 0)

    def test_non_roster_day_is_folded_extra_visit(self):
        self.corp.visit_days = str((self.today.weekday() + 3) % 7)
        self.corp.save()
        r = self.pclient().get(self.home)
        self.assertContains(r, "Not a usual visit day")
        self.assertEqual(self.pclient().post(self.send, self.sample_post()).status_code, 302)
        self.assertEqual(CorporateLog.objects.count(), 1)

    def test_unassigned_physio_cannot_send(self):
        self.corp.physios.remove(self.physio)
        r = self.pclient().post(self.send, self.sample_post())
        self.assertEqual(r.status_code, 404)
        self.assertNotContains(self.pclient().get(self.home), "DTICI")

    def test_clinic_therapist_sees_both(self):
        t = list(self.optra.roster_on(self.today))[0]
        self.corp.physios.add(t)
        u = User.objects.create_user("both", password="x-very-long-pass-8", role=Role.THERAPIST, therapist=t)
        r = verified_client(Client(), u).get(self.home)
        self.assertContains(r, "How was your day?")
        self.assertContains(r, "Send DTICI log")

    def test_physio_cannot_see_corporate_pages(self):
        c = self.pclient()
        for name, args in (("index", []), ("manage", []), ("detail", [self.corp.id]), ("settings", [self.corp.id])):
            self.assertEqual(c.get(reverse(f"corporate:{name}", args=args)).status_code, 403, name)


class AdminTests(CorporateTestBase):
    def test_receptionist_has_no_access(self):
        c = verified_client(self.client, self.user)
        self.assertEqual(c.get(reverse("corporate:index")).status_code, 403)
        self.assertNotContains(c.get(reverse("records:dashboard")), "Corporate log")

    def test_admin_add_rename_days_delete(self):
        c = verified_client(self.client, self.admin)
        self.assertContains(c.get(reverse("records:dashboard")), "Corporate log")
        r = c.post(reverse("corporate:manage"), {"name": "Acme", "days": ["1", "3"]})
        acme = Corporate.objects.get(name="Acme")
        self.assertRedirects(r, reverse("corporate:settings", args=[acme.id]))
        self.assertEqual(acme.roster_label, "Tue, Thu")
        self.assertEqual(acme.fields.count(), 7)
        self.assertEqual(acme.fields.get(label="Floor visit").kind, "text")
        s = reverse("corporate:settings", args=[acme.id])
        c.post(s, {"action": "rename", "name": "Acme Ltd"})
        c.post(s, {"action": "days", "days": ["0"]})
        acme.refresh_from_db()
        self.assertEqual((acme.name, acme.visit_days), ("Acme Ltd", "0"))
        c.post(reverse("corporate:delete", args=[acme.id]), {"confirm": "yes"})
        self.assertFalse(Corporate.objects.filter(pk=acme.id).exists())

    def test_assign_unassign_and_new_physio(self):
        c = verified_client(self.client, self.admin)
        s = reverse("corporate:settings", args=[self.corp.id])
        t = list(self.optra.roster_on(self.today))[0]
        c.post(s, {"action": "assign", "therapist": t.id})
        self.assertIn(t, self.corp.physios.all())
        c.post(s, {"action": "unassign", "therapist": self.physio.id})
        self.assertNotIn(self.physio, self.corp.physios.all())
        c.post(s, {"action": "new_physio", "physio_name": "Dr. New"})
        new = Therapist.objects.get(name="Dr. New")
        self.assertIn(new, self.corp.physios.all())
        self.assertFalse(new.clinics.exists())
        # The new corporate-only physio can be given a login.
        r = c.get(reverse("accounts:user_new") + f"?role=therapist&therapist={new.id}")
        self.assertContains(r, "Dr. New")

    def test_fields_edit_keeps_old_values(self):
        self.pclient().post(self.send, self.sample_post())
        c = verified_client(self.client, self.admin)
        s = reverse("corporate:settings", args=[self.corp.id])
        f = self.field("Floor ergo talk")
        c.post(s, {"action": "field_remove", "field": f.id})
        c.post(s, {"action": "field_add", "label": "Workshop", "kind": "number"})
        self.assertEqual([x.label for x in self.corp.active_fields()][-1], "Workshop")
        r = c.get(reverse("corporate:detail", args=[self.corp.id]))
        self.assertContains(r, "Floor ergo talk (removed)")
        self.assertContains(r, "Workshop")

    def test_detail_missing_edit_delete_and_excel(self):
        c = verified_client(self.client, self.admin)
        d = reverse("corporate:detail", args=[self.corp.id])
        self.assertContains(c.get(d), "No log for")
        self.pclient().post(self.send, self.sample_post())
        r = c.get(d)
        self.assertContains(r, "NXT 2C- 2 ,3, 4, 5")
        log = CorporateLog.objects.get()
        c.post(reverse("corporate:log_edit", args=[log.id]), {"visited": "yes", f"f_{self.field('Scheduled').id}": "5"})
        log.refresh_from_db()
        self.assertEqual(log.value_for(self.field("Scheduled")), 5)
        self.assertIsNotNone(log.updated_at)
        r = c.get(d + "?format=xlsx")
        self.assertEqual(r["Content-Type"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        c.post(reverse("corporate:log_delete", args=[log.id]), {"confirm": "yes"})
        self.assertFalse(CorporateLog.objects.exists())

    def test_admin_adds_log_for_any_past_day(self):
        c = verified_client(self.client, self.admin)
        day = self.today - timedelta(days=10)
        r = c.post(reverse("corporate:log_new", args=[self.corp.id]),
                   {"therapist": self.physio.id, "day": day.isoformat(), "visited": "yes"})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(CorporateLog.objects.get().from_physio)

    def test_feature_switch_off(self):
        self.admin.feature_overrides = {"corporate_logs": False, "manage_corporates": False}
        self.admin.save()
        c = verified_client(self.client, self.admin)
        self.assertEqual(c.get(reverse("corporate:index")).status_code, 403)


class SummaryTests(CorporateTestBase):
    def test_summary_includes_corporate_on_visit_day(self):
        text = build_summary(self.today, [self.optra], corporate=True)
        self.assertIn("Corporate visits", text)
        self.assertIn("❌ DTICI: no log yet (Dr. Corp)", text)
        self.pclient().post(self.send, self.sample_post())
        text = build_summary(self.today, [self.optra], corporate=True)
        self.assertIn("🏢 DTICI, Dr. Corp", text)
        self.assertIn("   Floor visit: NXT 2C- 2 ,3, 4, 5", text)
        self.assertIn("   Floor ergo talk: 12", text)
        self.assertNotIn("Corporate", build_summary(self.today, [self.optra]))

    def test_no_section_on_other_days(self):
        other = self.today - timedelta(days=1)
        self.assertNotIn("Corporate", build_summary(other, [self.optra], corporate=True))
