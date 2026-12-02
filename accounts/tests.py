from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django_otp.oath import TOTP
from django_otp.plugins.otp_totp.models import TOTPDevice

from accounts.models import AuditLog, Role, User

PW = "correct-horse-battery-9"


def current_code(device):
    t = TOTP(device.bin_key, device.step, device.t0, device.digits, device.drift)
    return f"{t.token():0{device.digits}d}"


@override_settings(OTP_TOTP_THROTTLE_FACTOR=0)
class TwoStepTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("asha", password=PW, role=Role.USER)

    def login(self, password=PW):
        return self.client.post(reverse("accounts:login"), {"username": "asha", "password": password})

    def test_first_login_sets_up_authenticator_then_shows_backup_codes(self):
        r = self.login()
        self.assertRedirects(r, reverse("accounts:two_step"), fetch_redirect_response=False)
        r = self.client.get(reverse("accounts:two_step"))
        self.assertRedirects(r, reverse("accounts:two_step_setup"), fetch_redirect_response=False)
        r = self.client.get(reverse("accounts:two_step_setup"))
        self.assertContains(r, "<svg")
        device = TOTPDevice.objects.get(user=self.user)
        r = self.client.post(reverse("accounts:two_step_setup"), {"code": "000000"})
        self.assertContains(r, "not right")
        r = self.client.post(reverse("accounts:two_step_setup"), {"code": current_code(device)})
        self.assertRedirects(r, reverse("accounts:backup_codes"), fetch_redirect_response=False)
        r = self.client.get(reverse("accounts:backup_codes"))
        self.assertEqual(len(r.context["codes"]), 10)
        self.assertEqual(self.client.get(reverse("records:dashboard")).status_code, 200)

    def _setup_device(self):
        d = TOTPDevice.objects.create(user=self.user, name="a", confirmed=True)
        return d

    def test_second_login_needs_code(self):
        d = self._setup_device()
        self.login()
        self.assertEqual(self.client.get(reverse("records:dashboard")).status_code, 302)
        r = self.client.post(reverse("accounts:two_step"), {"code": current_code(d)})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.client.get(reverse("records:dashboard")).status_code, 200)
        self.assertTrue(AuditLog.objects.filter(action="login", username="asha").exists())

    def test_backup_code_works_once(self):
        from accounts.views import _new_backup_codes
        self._setup_device()
        codes = _new_backup_codes(self.user)
        self.login()
        self.client.post(reverse("accounts:two_step"), {"code": codes[0]})
        self.assertEqual(self.client.get(reverse("records:dashboard")).status_code, 200)
        self.client.post(reverse("accounts:logout"))
        self.login()
        r = self.client.post(reverse("accounts:two_step"), {"code": codes[0]})
        self.assertContains(r, "not right")

    def test_lockout_after_5_wrong_passwords(self):
        for _ in range(5):
            self.login("wrong-password")
        r = self.login()  # correct password, but locked
        self.assertContains(r, "locked")
        self.assertFalse("_auth_user_id" in self.client.session)

    def test_wrong_codes_lock_and_sign_out(self):
        self._setup_device()
        self.login()
        for _ in range(5):
            r = self.client.post(reverse("accounts:two_step"), {"code": "000000"})
        self.assertRedirects(r, reverse("accounts:login"), fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_locked())


class RoleTests(TestCase):
    def test_only_one_superadmin(self):
        User.objects.create_user("sukrit", password=PW, role=Role.SUPERADMIN)
        other = User(username="x", role=Role.SUPERADMIN)
        with self.assertRaises(ValidationError):
            other.full_clean()

    def test_feature_defaults_and_overrides(self):
        u = User.objects.create_user("r", password=PW, role=Role.USER)
        a = User.objects.create_user("a", password=PW, role=Role.ADMIN)
        self.assertTrue(u.has_feature("submit_entry"))
        self.assertFalse(u.has_feature("export"))
        self.assertTrue(a.has_feature("export"))
        self.assertFalse(a.has_feature("reset_two_step"))
        a.feature_overrides = {"reset_two_step": True, "export": False}
        self.assertFalse(a.has_feature("reset_two_step"))  # super admin only, cannot be granted
        self.assertFalse(a.has_feature("export"))

    def test_audit_log_is_append_only(self):
        AuditLog.objects.create(action="test")
        log = AuditLog.objects.get()
        log.action = "changed"
        with self.assertRaises(ValidationError):
            log.save()
        with self.assertRaises(ValidationError):
            log.delete()


class PublicPagesTests(TestCase):
    def test_privacy_and_terms_open_without_login(self):
        for url in ("/privacy/", "/terms/"):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
