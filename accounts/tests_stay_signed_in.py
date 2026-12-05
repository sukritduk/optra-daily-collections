from django.conf import settings
from django.contrib.sessions.models import Session
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django_otp.plugins.otp_totp.models import TOTPDevice

from accounts.models import AuditLog, Role, User
from accounts.tests import PW, current_code

LONG = settings.REMEMBER_ME_DAYS * 24 * 60 * 60


@override_settings(OTP_TOTP_THROTTLE_FACTOR=0)
class StaySignedInTests(TestCase):
    def make(self, username, role):
        u = User.objects.create_user(username, password=PW, role=role)
        d = TOTPDevice.objects.create(user=u, name="a", confirmed=True)
        return u, d

    def sign_in(self, client, user, device, remember=True, code=None):
        data = {"username": user.username, "password": PW}
        if remember:
            data["remember"] = "1"
        client.post(reverse("accounts:login"), data)
        client.post(reverse("accounts:two_step"), {"code": code or current_code(device)})
        self.assertEqual(client.get(reverse("records:dashboard")).status_code, 200)

    def cookie(self, client):
        return client.cookies[settings.SESSION_COOKIE_NAME]

    def test_admin_who_ticks_box_gets_lasting_cookie(self):
        u, d = self.make("boss", Role.ADMIN)
        self.sign_in(self.client, u, d)
        c = self.cookie(self.client)
        # A dated cookie survives the phone closing the home-screen app.
        self.assertEqual(int(c["max-age"]), LONG)
        self.assertTrue(c["expires"])
        self.assertEqual(self.client.session.get_expiry_age(), LONG)
        self.assertFalse(self.client.session.get_expire_at_browser_close())
        log = AuditLog.objects.filter(action="login", username="boss").latest("id")
        self.assertTrue(log.new_value["kept_signed_in"])

    def test_superadmin_also_allowed(self):
        u, d = self.make("top", Role.SUPERADMIN)
        self.sign_in(self.client, u, d)
        self.assertEqual(self.client.session.get_expiry_age(), LONG)

    def test_admin_without_box_keeps_short_session(self):
        u, d = self.make("boss", Role.ADMIN)
        self.sign_in(self.client, u, d, remember=False)
        self.assertEqual(self.client.session.get_expiry_age(), 30 * 60)
        self.assertTrue(self.client.session.get_expire_at_browser_close())

    def test_therapist_who_ticks_box_gets_lasting_cookie(self):
        u, d = self.make("physio", Role.THERAPIST)
        self.client.post(reverse("accounts:login"), {"username": "physio", "password": PW, "remember": "1"})
        self.client.post(reverse("accounts:two_step"), {"code": current_code(d)})
        self.assertEqual(self.client.session.get_expiry_age(), LONG)
        self.assertFalse(self.client.session.get_expire_at_browser_close())

    def test_receptionist_box_ignored(self):
        for name, role in (("desk", Role.USER),):
            u, d = self.make(name, role)
            c = Client()
            c.post(reverse("accounts:login"), {"username": name, "password": PW, "remember": "1"})
            c.post(reverse("accounts:two_step"), {"code": current_code(d)})
            self.assertEqual(c.session.get_expiry_age(), 30 * 60, name)
            self.assertTrue(c.session.get_expire_at_browser_close(), name)

    def test_password_step_alone_is_not_remembered(self):
        u, d = self.make("boss", Role.ADMIN)
        self.client.post(reverse("accounts:login"), {"username": "boss", "password": PW, "remember": "1"})
        self.assertEqual(self.client.session.get_expiry_age(), 30 * 60)

    def test_logout_still_ends_it(self):
        u, d = self.make("boss", Role.ADMIN)
        self.sign_in(self.client, u, d)
        self.client.post(reverse("accounts:logout"))
        self.assertEqual(self.client.get(reverse("records:dashboard")).status_code, 302)

    def test_sign_out_other_devices_keeps_this_one(self):
        u, d = self.make("boss", Role.ADMIN)
        phone, pc = Client(), Client()
        from accounts.views import _new_backup_codes
        codes = _new_backup_codes(u)  # same TOTP code can't be used twice
        self.sign_in(phone, u, d)
        self.sign_in(pc, u, d, code=codes[0])
        pc.post(reverse("accounts:sign_out_others"))
        self.assertEqual(pc.get(reverse("records:dashboard")).status_code, 200)
        self.assertEqual(phone.get(reverse("records:dashboard")).status_code, 302)

    def test_superadmin_can_sign_someone_out_everywhere(self):
        top, td = self.make("top", Role.SUPERADMIN)
        boss, bd = self.make("boss", Role.ADMIN)
        lost_phone = Client()
        self.sign_in(lost_phone, boss, bd)
        self.sign_in(self.client, top, td)
        self.client.post(reverse("accounts:user_action", args=[boss.pk]), {"action": "sign_out_everywhere"})
        self.assertEqual(lost_phone.get(reverse("records:dashboard")).status_code, 302)
        self.assertEqual(self.client.get(reverse("records:dashboard")).status_code, 200)
        self.assertTrue(AuditLog.objects.filter(action="signed_out_everywhere", target="boss").exists())

    def test_reset_two_step_also_signs_out(self):
        top, td = self.make("top", Role.SUPERADMIN)
        boss, bd = self.make("boss", Role.ADMIN)
        other = Client()
        self.sign_in(other, boss, bd)
        self.sign_in(self.client, top, td)
        self.client.post(reverse("accounts:user_action", args=[boss.pk]), {"action": "reset_two_step"})
        self.assertEqual(other.get(reverse("records:dashboard")).status_code, 302)

    def test_login_page_shows_box(self):
        self.assertContains(self.client.get(reverse("accounts:login")), "Keep me signed in on this phone")
