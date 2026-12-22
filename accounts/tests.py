import re
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import LoginCode, LoginCodeError

User = get_user_model()

CODE_RE = re.compile(r"\b(\d{6})\b")


def code_from_email(message):
    return CODE_RE.search(message.body).group(1)


@override_settings(LOGIN_CODE_RESEND_SECONDS=0)
class LoginCodeModelTests(TestCase):
    def test_issue_returns_six_digit_code_and_stores_only_hash(self):
        login_code, code = LoginCode.issue("Someone@Example.com", ip="203.0.113.9")
        self.assertRegex(code, r"^\d{6}$")
        self.assertEqual(login_code.email, "someone@example.com")
        self.assertNotIn(code, login_code.code_hash)
        self.assertTrue(login_code.is_usable)

    def test_verify_consumes_code(self):
        _, code = LoginCode.issue("a@example.com")
        self.assertTrue(LoginCode.verify("A@example.com", code))
        with self.assertRaises(LoginCodeError):
            LoginCode.verify("a@example.com", code)

    def test_wrong_code_counts_attempts_then_locks(self):
        _, code = LoginCode.issue("a@example.com")
        for _ in range(5):
            with self.assertRaises(LoginCodeError):
                LoginCode.verify("a@example.com", "000000" if code != "000000" else "111111")
        # Even the right code is refused once the attempt limit is hit.
        with self.assertRaises(LoginCodeError):
            LoginCode.verify("a@example.com", code)

    def test_expired_code_is_rejected(self):
        login_code, code = LoginCode.issue("a@example.com")
        login_code.expires_at = timezone.now() - timedelta(seconds=1)
        login_code.save()
        with self.assertRaises(LoginCodeError):
            LoginCode.verify("a@example.com", code)

    def test_new_code_retires_the_one_it_replaces(self):
        old, first = LoginCode.issue("a@example.com", ip="203.0.113.9")
        new, second = LoginCode.issue("a@example.com", ip="203.0.113.9", replaces=old.pk)
        with self.assertRaises(LoginCodeError):
            LoginCode.verify("a@example.com", first, code_id=old.pk)
        with self.assertRaisesRegex(LoginCodeError, "not correct"):
            LoginCode.verify("a@example.com", first, code_id=new.pk)
        self.assertTrue(LoginCode.verify("a@example.com", second, code_id=new.pk))

    def test_another_request_leaves_existing_code_alone(self):
        mine, code = LoginCode.issue("a@example.com", ip="203.0.113.9")
        LoginCode.issue("a@example.com", ip="198.51.100.7")
        self.assertTrue(LoginCode.verify("a@example.com", code, code_id=mine.pk))

    def test_hourly_limit_is_per_network(self):
        with override_settings(LOGIN_CODE_MAX_PER_HOUR=2):
            for _ in range(2):
                LoginCode.issue("a@example.com", ip="198.51.100.7")
            with self.assertRaisesRegex(LoginCodeError, "Too many codes"):
                LoginCode.issue("a@example.com", ip="198.51.100.7")
            LoginCode.issue("a@example.com", ip="203.0.113.9")

    @override_settings(LOGIN_CODE_MAX_FAILURES_PER_HOUR=7)
    def test_wrong_guesses_are_capped_per_address_across_codes(self):
        login_codes = [
            LoginCode.issue("a@example.com", ip=f"198.51.100.{n}") for n in range(1, 4)
        ]
        for login_code, code in login_codes[:2]:
            wrong = "000000" if code != "000000" else "111111"
            for _ in range(4):
                with self.assertRaises(LoginCodeError):
                    LoginCode.verify("a@example.com", wrong, code_id=login_code.pk)
        # 8 wrong guesses so far: even the right code for a fresh one is refused
        login_code, code = login_codes[2]
        with self.assertRaisesRegex(LoginCodeError, "this address"):
            LoginCode.verify("a@example.com", code, code_id=login_code.pk)

    @override_settings(LOGIN_CODE_MAX_FAILURES_PER_HOUR=100, LOGIN_CODE_MAX_FAILURES_PER_DAY=6)
    def test_wrong_guesses_are_capped_per_day(self):
        old, code = LoginCode.issue("a@example.com", ip="198.51.100.1")
        LoginCode.objects.filter(pk=old.pk).update(
            attempts=6, created=timezone.now() - timedelta(hours=5)
        )
        login_code, code = LoginCode.issue("a@example.com", ip="198.51.100.2")
        with self.assertRaisesRegex(LoginCodeError, "tomorrow"):
            LoginCode.verify("a@example.com", code, code_id=login_code.pk)

    def test_old_codes_are_pruned(self):
        old, _ = LoginCode.issue("a@example.com", ip="198.51.100.1")
        LoginCode.objects.filter(pk=old.pk).update(created=timezone.now() - timedelta(days=3))
        LoginCode.issue("b@example.com", ip="198.51.100.1")
        self.assertFalse(LoginCode.objects.filter(pk=old.pk).exists())

    def test_code_issued_on_the_host_works_in_a_web_sign_in(self):
        session_code, _ = LoginCode.issue("a@example.com", ip="203.0.113.9")
        _, host_code = LoginCode.issue("a@example.com")
        self.assertTrue(LoginCode.verify("a@example.com", host_code, code_id=session_code.pk))
        session_code.refresh_from_db()
        self.assertFalse(session_code.is_usable)

    def test_code_issued_on_the_host_is_long(self):
        _, host_code = LoginCode.issue("a@example.com")
        self.assertRegex(host_code, r"^\d{12}$")

    @override_settings(LOGIN_CODE_MAX_FAILURES_PER_HOUR=5)
    def test_code_issued_on_the_host_works_for_a_locked_out_address(self):
        # Someone has used up the address's wrong guesses...
        theirs, code = LoginCode.issue("a@example.com", ip="198.51.100.7")
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            with self.assertRaises(LoginCodeError):
                LoginCode.verify("a@example.com", wrong, code_id=theirs.pk)
        mine, my_code = LoginCode.issue("a@example.com", ip="203.0.113.9")
        with self.assertRaisesRegex(LoginCodeError, "this address"):
            LoginCode.verify("a@example.com", my_code, code_id=mine.pk)
        # ...and the owner still gets in with a code from the host
        _, host_code = LoginCode.issue("a@example.com")
        self.assertTrue(LoginCode.verify("a@example.com", host_code, code_id=mine.pk))
        with self.assertRaises(LoginCodeError):
            LoginCode.verify("a@example.com", host_code, code_id=mine.pk)

    def test_wrong_guesses_at_a_host_code_still_count(self):
        mine, _ = LoginCode.issue("a@example.com", ip="203.0.113.9")
        LoginCode.issue("a@example.com")
        with self.assertRaisesRegex(LoginCodeError, "not correct"):
            LoginCode.verify("a@example.com", "0" * 12, code_id=mine.pk)
        mine.refresh_from_db()
        self.assertEqual(mine.attempts, 1)
        self.assertEqual(LoginCode.recent_failures("a@example.com"), 1)

    @override_settings(LOGIN_CODE_MAX_PER_HOUR_PER_ADDRESS=3)
    def test_hourly_limit_per_address_across_networks(self):
        for n in range(1, 4):
            LoginCode.issue("a@example.com", ip=f"198.51.100.{n}")
        with self.assertRaisesRegex(LoginCodeError, "Too many codes"):
            LoginCode.issue("a@example.com", ip="198.51.100.9")
        # Another address isn't affected, and the host can still issue one
        LoginCode.issue("b@example.com", ip="198.51.100.9")
        _, host_code = LoginCode.issue("a@example.com")
        self.assertTrue(LoginCode.verify("a@example.com", host_code))

    @override_settings(LOGIN_CODE_MAX_PER_DAY_PER_ADDRESS=3)
    def test_daily_limit_per_address_across_networks(self):
        for n in range(1, 4):
            login_code, _ = LoginCode.issue("a@example.com", ip=f"198.51.100.{n}")
            LoginCode.objects.filter(pk=login_code.pk).update(
                created=timezone.now() - timedelta(hours=2 + n)
            )
        with self.assertRaisesRegex(LoginCodeError, "tomorrow"):
            LoginCode.issue("a@example.com", ip="198.51.100.9")
        # A day later the oldest no longer counts; the host is never held back
        LoginCode.issue("a@example.com")
        LoginCode.objects.filter(requested_ip="198.51.100.1").update(
            created=timezone.now() - timedelta(hours=25)
        )
        LoginCode.objects.filter(requested_ip__isnull=True).delete()
        LoginCode.issue("a@example.com", ip="198.51.100.9")

    def test_codes_are_per_address(self):
        _, code = LoginCode.issue("a@example.com")
        LoginCode.issue("b@example.com")
        with self.assertRaises(LoginCodeError):
            LoginCode.verify("b@example.com", code)

    @override_settings(LOGIN_CODE_RESEND_SECONDS=30)
    def test_resend_too_soon_is_refused(self):
        LoginCode.issue("a@example.com")
        with self.assertRaisesRegex(LoginCodeError, "just sent"):
            LoginCode.issue("a@example.com")

    @override_settings(LOGIN_CODE_MAX_PER_HOUR=2)
    def test_hourly_limit(self):
        LoginCode.issue("a@example.com")
        LoginCode.issue("a@example.com")
        with self.assertRaisesRegex(LoginCodeError, "Too many codes"):
            LoginCode.issue("a@example.com")


    def test_attempt_limit_holds_for_stale_copies(self):
        # Parallel guesses each load the code before any of them saves. The
        # count has to come from the database, not from those copies.
        login_code, code = LoginCode.issue("a@example.com", ip="203.0.113.9")
        LoginCode.objects.filter(pk=login_code.pk).update(attempts=5)
        with self.assertRaisesRegex(LoginCodeError, "Too many"):
            LoginCode.verify("a@example.com", code)

    def test_code_marked_used_elsewhere_does_not_sign_in(self):
        login_code, code = LoginCode.issue("a@example.com", ip="203.0.113.9")
        real_refresh = LoginCode.refresh_from_db

        def used_by_another_request(self, *args, **kwargs):
            LoginCode.objects.filter(pk=self.pk).update(used_at=timezone.now())
            return real_refresh(self, *args, **kwargs)

        with mock.patch.object(LoginCode, "refresh_from_db", used_by_another_request):
            with self.assertRaisesRegex(LoginCodeError, "expired"):
                LoginCode.verify("a@example.com", code)

    def test_undeliverable_code_can_never_be_verified(self):
        login_code, code = LoginCode.issue("a@example.com", deliverable=False)
        self.assertIsNone(code)
        with self.assertRaisesRegex(LoginCodeError, "not correct"):
            LoginCode.verify("a@example.com", "000000")

    def arrives_together(self, **row):
        # Another request's row saved after this one's first check of the
        # limits and before its own row: what requests arriving together do
        def other_request(now=None):
            LoginCode.objects.create(
                code_hash="x", expires_at=timezone.now() + timedelta(minutes=10), **row
            )
            return 0

        return mock.patch.object(LoginCode, "prune", side_effect=other_request)

    @override_settings(LOGIN_CODE_MAX_PER_HOUR=1)
    def test_hourly_limit_holds_for_requests_arriving_together(self):
        with self.arrives_together(email="a@example.com", requested_ip="203.0.113.9"):
            with self.assertRaisesRegex(LoginCodeError, "Too many codes"):
                LoginCode.issue("a@example.com", ip="203.0.113.9")
        self.assertEqual(LoginCode.objects.count(), 1)

    @override_settings(LOGIN_CODE_MAX_PER_HOUR_PER_IP=1)
    def test_ip_limit_holds_for_requests_arriving_together(self):
        with self.arrives_together(email="b@example.com", requested_ip="203.0.113.9"):
            with self.assertRaisesRegex(LoginCodeError, "your network"):
                LoginCode.issue("a@example.com", ip="203.0.113.9")
        self.assertEqual(LoginCode.objects.count(), 1)

    @override_settings(LOGIN_CODE_RESEND_SECONDS=30)
    def test_resend_wait_lets_the_first_of_two_requests_through(self):
        with self.arrives_together(email="a@example.com", requested_ip="203.0.113.9"):
            with self.assertRaisesRegex(LoginCodeError, "just sent"):
                LoginCode.issue("a@example.com", ip="203.0.113.9")
        first = LoginCode.objects.get()
        # The earlier row isn't held up by the later one
        LoginCode.check_limits("a@example.com", "203.0.113.9", claimed=first)

    def test_refused_request_leaves_the_previous_code_working(self):
        old, code = LoginCode.issue("a@example.com", ip="203.0.113.9")
        with override_settings(LOGIN_CODE_RESEND_SECONDS=30):
            with self.assertRaises(LoginCodeError):
                LoginCode.issue("a@example.com", ip="203.0.113.9", replaces=old.pk)
        self.assertTrue(LoginCode.verify("a@example.com", code, code_id=old.pk))

    @override_settings(LOGIN_CODE_MAX_PER_HOUR_PER_IP=2)
    def test_hourly_limit_per_ip(self):
        LoginCode.issue("a@example.com", ip="203.0.113.9")
        LoginCode.issue("b@example.com", ip="203.0.113.9")
        with self.assertRaisesRegex(LoginCodeError, "your network"):
            LoginCode.issue("c@example.com", ip="203.0.113.9")
        LoginCode.issue("c@example.com", ip="203.0.113.10")


@override_settings(LOGIN_CODE_RESEND_SECONDS=0)
class LoginFlowTests(TestCase):
    def request_code(self, email="new@example.com", **extra):
        return self.client.post(reverse("accounts:login"), {"email": email, **extra})

    def test_login_page_renders(self):
        response = self.client.get(reverse("accounts:login"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Send me a code")

    def test_unknown_address_registers_on_first_verified_code(self):
        response = self.request_code("New@Example.com")
        self.assertRedirects(response, reverse("accounts:verify"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["new@example.com"])
        # No account until the code is verified.
        self.assertFalse(User.objects.filter(email="new@example.com").exists())

        code = code_from_email(mail.outbox[0])
        response = self.client.post(reverse("accounts:verify"), {"code": code})
        self.assertRedirects(response, "/", fetch_redirect_response=False)

        user = User.objects.get(email="new@example.com")
        # The first person from a domain is its client's admin
        self.assertEqual(user.user_type, "clientAdmin")
        self.assertFalse(user.has_usable_password())
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

    def test_existing_user_signs_in_and_honours_next(self):
        user = User.objects.create_user("old@example.com")
        self.request_code("old@example.com", next="/newdomainfiles/")
        code = code_from_email(mail.outbox[0])
        response = self.client.post(reverse("accounts:verify"), {"code": code})
        self.assertRedirects(response, "/newdomainfiles/", fetch_redirect_response=False)
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

    def test_unsafe_next_is_ignored(self):
        self.request_code(next="https://evil.example/phish")
        code = code_from_email(mail.outbox[0])
        response = self.client.post(reverse("accounts:verify"), {"code": code})
        self.assertRedirects(response, "/", fetch_redirect_response=False)

    def test_wrong_code_shows_error_and_stays_logged_out(self):
        self.request_code()
        code = code_from_email(mail.outbox[0])
        wrong = "000000" if code != "000000" else "111111"
        response = self.client.post(reverse("accounts:verify"), {"code": wrong})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "not correct")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_verify_without_requesting_redirects_to_login(self):
        response = self.client.get(reverse("accounts:verify"))
        self.assertRedirects(response, reverse("accounts:login"))

    def test_resend_sends_new_code(self):
        self.request_code()
        response = self.client.post(reverse("accounts:resend"))
        self.assertRedirects(response, reverse("accounts:verify"))
        self.assertEqual(len(mail.outbox), 2)
        # Only the newest code works.
        first, second = (code_from_email(m) for m in mail.outbox)
        self.client.post(reverse("accounts:verify"), {"code": first})
        self.assertNotIn("_auth_user_id", self.client.session)
        self.client.post(reverse("accounts:verify"), {"code": second})
        self.assertIn("_auth_user_id", self.client.session)

    def test_deactivated_user_gets_no_code_but_same_response(self):
        User.objects.create_user("gone@example.com", is_active=False)
        response = self.request_code("gone@example.com")
        self.assertRedirects(response, reverse("accounts:verify"))
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(OPEN_REGISTRATION=False)
    def test_closed_registration_sends_nothing_to_unknown_address(self):
        response = self.request_code("stranger@example.com")
        self.assertRedirects(response, reverse("accounts:verify"))
        self.assertEqual(len(mail.outbox), 0)
        User.objects.create_user("member@example.com")
        self.request_code("member@example.com")
        self.assertEqual(len(mail.outbox), 1)

    def test_addresses_that_cannot_sign_in_answer_like_ones_that_can(self):
        User.objects.create_user("gone@example.com", is_active=False)
        with override_settings(LOGIN_CODE_RESEND_SECONDS=60, OPEN_REGISTRATION=False):
            for email in ("gone@example.com", "stranger@example.com"):
                self.assertRedirects(self.request_code(email), reverse("accounts:verify"))
                response = self.request_code(email)
                self.assertContains(response, "just sent")
                response = self.client.post(reverse("accounts:verify"), {"code": "123456"})
                self.assertContains(response, "not correct")
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(User.objects.filter(email="stranger@example.com").exists())

    def test_forwarded_header_is_ignored_without_a_proxy(self):
        self.client.post(
            reverse("accounts:login"),
            {"email": "new@example.com"},
            HTTP_X_FORWARDED_FOR="198.51.100.7",
        )
        self.assertEqual(LoginCode.objects.get().requested_ip, "127.0.0.1")
        with override_settings(SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https")):
            self.client.post(
                reverse("accounts:login"),
                {"email": "other@example.com"},
                HTTP_X_FORWARDED_FOR="198.51.100.7, 203.0.113.5",
            )
        self.assertEqual(
            LoginCode.objects.get(email="other@example.com").requested_ip, "203.0.113.5"
        )

    def test_failed_send_goes_on_to_the_code_form(self):
        with mock.patch("accounts.views.send_mail", side_effect=OSError("SMTP down")):
            response = self.request_code()
            self.assertRedirects(
                response, reverse("accounts:verify"), fetch_redirect_response=False
            )
            response = self.client.get(reverse("accounts:verify"))
            self.assertContains(response, "couldn&#x27;t send the email")
            response = self.client.post(reverse("accounts:resend"), follow=True)
            self.assertNotContains(response, "on its way")

    def test_email_says_where_the_code_works(self):
        self.request_code()
        self.assertIn("only works in that browser", mail.outbox[0].body)
        self.assertNotIn("/accounts/verify/", mail.outbox[0].body)

    def test_request_without_a_client_address_is_not_a_host_code(self):
        # gunicorn on a unix socket: no REMOTE_ADDR
        for email in ("a@example.com", "b@example.com"):
            self.client_class().post(
                reverse("accounts:login"), {"email": email}, REMOTE_ADDR=""
            )
        self.assertEqual(
            set(LoginCode.objects.values_list("requested_ip", flat=True)), {"0.0.0.0"}
        )
        self.assertRegex(mail.outbox[0].body, r"\b\d{6}\b")
        self.assertNotRegex(mail.outbox[0].body, r"\d{7}")
        # ...so the limits apply, with every such request counted together
        with override_settings(LOGIN_CODE_MAX_PER_HOUR_PER_IP=2):
            response = self.client.post(
                reverse("accounts:login"), {"email": "c@example.com"}, REMOTE_ADDR=""
            )
        self.assertContains(response, "your network")
        self.assertEqual(len(mail.outbox), 2)

    def test_code_without_a_client_address_stays_in_its_session(self):
        self.client.post(reverse("accounts:login"), {"email": "a@example.com"}, REMOTE_ADDR="")
        code = code_from_email(mail.outbox[0])
        other = self.client_class()
        other.post(reverse("accounts:login"), {"email": "a@example.com"}, REMOTE_ADDR="")
        other.post(reverse("accounts:verify"), {"code": code})
        self.assertNotIn("_auth_user_id", other.session)

    def test_forwarded_address_forms(self):
        from .views import _client_ip, _ip_address

        self.assertEqual(_ip_address("203.0.113.5:4711"), "203.0.113.5")
        self.assertEqual(_ip_address("[2001:db8::1]:4711"), "2001:db8::1")
        self.assertEqual(_ip_address(" 2001:db8::1 "), "2001:db8::1")
        self.assertIsNone(_ip_address("unknown"))
        self.assertIsNone(_ip_address(""))
        # An entry that isn't an address falls back to the connection's
        request = mock.Mock(
            spec=["META"],
            META={"HTTP_X_FORWARDED_FOR": "198.51.100.7, unknown", "REMOTE_ADDR": "10.0.0.2"},
        )
        with override_settings(SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https")):
            self.assertEqual(_client_ip(request), "10.0.0.2")

    def test_client_address_behind_two_proxies(self):
        from .views import _client_ip

        def request(header):
            return mock.Mock(
                spec=["META"], META={"HTTP_X_FORWARDED_FOR": header, "REMOTE_ADDR": "10.0.0.2"}
            )

        chain = "203.0.113.99, 198.51.100.7, 192.0.2.44"  # spoofed, client, CDN node
        with override_settings(SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https")):
            self.assertEqual(_client_ip(request(chain)), "192.0.2.44")
            with override_settings(TRUSTED_PROXY_COUNT=2):
                self.assertEqual(_client_ip(request(chain)), "198.51.100.7")
                # A request that skipped the CDN has a shorter header
                self.assertEqual(_client_ip(request("198.51.100.7")), "198.51.100.7")

    def test_missing_address_is_warned_about_once(self):
        from . import views

        with mock.patch.object(views, "_warned_no_address", False):
            with self.assertLogs("accounts.views", level="WARNING") as logs:
                for email in ("a@example.com", "b@example.com"):
                    self.client_class().post(
                        reverse("accounts:login"), {"email": email}, REMOTE_ADDR=""
                    )
        warnings = [line for line in logs.output if "no client address" in line]
        self.assertEqual(len(warnings), 1)

    def test_rate_limit_error_is_shown_on_form(self):
        with override_settings(LOGIN_CODE_RESEND_SECONDS=60):
            self.request_code()
            response = self.request_code()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "just sent")
        self.assertEqual(len(mail.outbox), 1)

    def test_someone_else_requesting_codes_does_not_cancel_mine(self):
        self.request_code("victim@example.com")
        code = code_from_email(mail.outbox[0])
        attacker = self.client_class()
        attacker.post(
            reverse("accounts:login"), {"email": "victim@example.com"}, REMOTE_ADDR="198.51.100.7"
        )
        for _ in range(5):
            attacker.post(reverse("accounts:verify"), {"code": "000000" if code != "000000" else "111111"})
        response = self.client.post(reverse("accounts:verify"), {"code": code})
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertIn("_auth_user_id", self.client.session)
        self.assertNotIn("_auth_user_id", attacker.session)

    def test_signed_in_user_without_access_is_not_sent_back_in_a_loop(self):
        user = User.objects.create_user("plain@example.com")
        self.client.force_login(user)
        response = self.client.get("/admin/", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "plain@example.com")
        self.assertContains(response, "which can't open that page")
        self.assertEqual(len(response.redirect_chain), 2)

    def test_signed_in_user_can_sign_in_as_someone_else(self):
        User.objects.create_user("plain@example.com")
        admin = User.objects.create_superuser("admin@example.com")
        self.client.force_login(User.objects.get(email="plain@example.com"))
        self.request_code("admin@example.com", next="/admin/")
        code = code_from_email(mail.outbox[0])
        response = self.client.post(reverse("accounts:verify"), {"code": code})
        self.assertRedirects(response, "/admin/", fetch_redirect_response=False)
        self.assertEqual(int(self.client.session["_auth_user_id"]), admin.pk)

    def test_signed_in_user_without_next_goes_home(self):
        self.client.force_login(User.objects.create_user("plain@example.com"))
        response = self.client.get(reverse("accounts:login"))
        self.assertRedirects(response, "/", fetch_redirect_response=False)

    def test_get_does_not_sign_out(self):
        self.client.force_login(User.objects.create_user("old@example.com"))
        response = self.client.get(reverse("accounts:logout"))
        self.assertContains(response, "Sign out")
        self.assertIn("_auth_user_id", self.client.session)
        self.client.get("/logout", follow=True)
        self.assertIn("_auth_user_id", self.client.session)

    def test_logout(self):
        user = User.objects.create_user("old@example.com")
        self.client.force_login(user)
        response = self.client.post(reverse("accounts:logout"))
        self.assertRedirects(response, reverse("accounts:login"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_protected_page_redirects_to_login(self):
        response = self.client.get("/newdomainfiles/")
        self.assertRedirects(
            response, f"{reverse('accounts:login')}?next=/newdomainfiles/",
            fetch_redirect_response=False,
        )

    def test_admin_login_uses_code_login(self):
        response = self.client.get("/admin/login/?next=/admin/")
        self.assertRedirects(
            response, f"{reverse('accounts:login')}?next=/admin/", fetch_redirect_response=False
        )

    def test_old_register_url_redirects(self):
        response = self.client.get("/register/")
        self.assertRedirects(response, reverse("accounts:login"), fetch_redirect_response=False)


class UserModelTests(TestCase):
    def test_create_superuser_has_no_password_and_admin_type(self):
        user = User.objects.create_superuser("Admin@Example.com")
        self.assertEqual(user.email, "admin@example.com")
        self.assertTrue(user.is_staff and user.is_superuser)
        self.assertEqual(user.user_type, "admin")
        self.assertFalse(user.has_usable_password())
        self.assertEqual(str(user), "admin@example.com")

    def test_email_is_unique(self):
        User.objects.create_user("a@example.com")
        from django.db import IntegrityError

        with self.assertRaises(IntegrityError):
            User.objects.create_user("a@example.com")

    def test_get_by_natural_key_is_case_insensitive(self):
        user = User.objects.create_user("a@example.com")
        self.assertEqual(User.objects.get_by_natural_key("A@EXAMPLE.COM"), user)


class AdminTests(TestCase):
    def test_admin_can_add_user_without_password(self):
        admin = User.objects.create_superuser("admin@example.com")
        self.client.force_login(admin)
        response = self.client.get("/admin/accounts/customuser/add/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "password")
        response = self.client.post(
            "/admin/accounts/customuser/add/",
            {"email": "staff@example.com", "user_type": "client", "first_name": "", "last_name": ""},
        )
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(email="staff@example.com")
        self.assertFalse(user.has_usable_password())

    def test_admin_change_page_renders(self):
        admin = User.objects.create_superuser("admin@example.com")
        self.client.force_login(admin)
        response = self.client.get(f"/admin/accounts/customuser/{admin.pk}/change/")
        self.assertEqual(response.status_code, 200)
        response = self.client.get("/admin/accounts/customuser/")
        self.assertEqual(response.status_code, 200)


class MigrationTests(TransactionTestCase):
    """0002 must keep existing accounts and give every one a unique email."""

    def test_fill_missing_emails(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor

        executor = MigrationExecutor(connection)
        executor.migrate([("accounts", "0001_initial")])
        OldUser = executor.loader.project_state([("accounts", "0001_initial")]).apps.get_model(
            "accounts", "CustomUser"
        )
        OldUser.objects.create(username="admin", email="", password="x", user_type="admin")
        OldUser.objects.create(username="alice", email="Alice@Example.com", password="x", user_type="client")
        OldUser.objects.create(username="bob", email="alice@example.com", password="x", user_type="client")
        OldUser.objects.create(username="carol", email="carol@example.com", password="x", user_type="client")
        # Already has the placeholder bob would get
        OldUser.objects.create(username="dave", email="bob@placeholder.invalid", password="x", user_type="client")

        executor = MigrationExecutor(connection)
        executor.migrate([("accounts", "0002_passwordless_email_login")])
        NewUser = executor.loader.project_state(
            [("accounts", "0002_passwordless_email_login")]
        ).apps.get_model("accounts", "CustomUser")

        emails = dict(NewUser.objects.values_list("pk", "email"))
        self.assertEqual(
            sorted(emails.values()),
            [
                "admin@placeholder.invalid", "alice@example.com", "bob+2@placeholder.invalid",
                "bob@placeholder.invalid", "carol@example.com",
            ],
        )
        self.assertFalse(hasattr(NewUser, "username"))


class EmailSettingsTests(TestCase):
    def load(self, **env):
        import importlib
        import os

        import Watchman.settings as watchman_settings

        keys = ("EMAIL_PORT", "EMAIL_USE_SSL", "EMAIL_USE_TLS")
        old = {k: os.environ.get(k) for k in keys}
        try:
            for k in keys:
                os.environ.pop(k, None)
            os.environ.update(env)
            loaded = importlib.reload(watchman_settings)
            return (loaded.EMAIL_USE_SSL, loaded.EMAIL_USE_TLS)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            importlib.reload(watchman_settings)

    def test_port_picks_ssl_or_tls(self):
        self.assertEqual(self.load(EMAIL_PORT="465"), (True, False))
        self.assertEqual(self.load(EMAIL_PORT="587"), (False, True))

    def test_explicit_tls_turns_off_the_port_default(self):
        self.assertEqual(self.load(EMAIL_USE_TLS="true"), (False, True))

    def test_turning_one_off_leaves_the_others_port_default(self):
        self.assertEqual(self.load(EMAIL_PORT="587", EMAIL_USE_SSL="false"), (False, True))
        self.assertEqual(self.load(EMAIL_PORT="465", EMAIL_USE_TLS="false"), (True, False))
        self.assertEqual(self.load(EMAIL_PORT="465", EMAIL_USE_SSL="false"), (False, False))
        self.assertEqual(self.load(EMAIL_PORT="25", EMAIL_USE_TLS="true"), (False, True))

    def test_both_is_refused(self):
        from django.core.exceptions import ImproperlyConfigured

        with self.assertRaises(ImproperlyConfigured):
            self.load(EMAIL_USE_TLS="true", EMAIL_USE_SSL="true")


@override_settings(LOGIN_CODE_RESEND_SECONDS=0)
class HostCodeFlowTests(TestCase):
    def test_host_code_signs_in_through_the_form(self):
        User.objects.create_user("old@example.com")
        self.client.post(reverse("accounts:login"), {"email": "old@example.com"})
        _, host_code = LoginCode.issue("old@example.com")
        response = self.client.get(reverse("accounts:verify"))
        self.assertContains(response, "6-digit code")
        response = self.client.post(reverse("accounts:verify"), {"code": host_code})
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertIn("_auth_user_id", self.client.session)

    def test_code_of_another_length_is_refused_by_the_form(self):
        self.client.post(reverse("accounts:login"), {"email": "old@example.com"})
        response = self.client.post(reverse("accounts:verify"), {"code": "12345678"})
        self.assertContains(response, "The code is 6 numbers.")
        self.assertEqual(LoginCode.objects.get().attempts, 0)
