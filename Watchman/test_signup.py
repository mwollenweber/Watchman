from io import StringIO
from unittest import mock

import dns.resolver
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.email_domains import (
    EmailDomainError,
    accepts_mail,
    business_domain,
    is_free_email_domain,
    registrable_domain,
)
from accounts.models import EmailDomainRule, LoginCode
from accounts.tests import code_from_email
from Watchman import onboarding
from Watchman.brand import BrandMatcher, brand_label
from Watchman.models import (
    AlertConfig,
    Client,
    ClientUser,
    Match,
    NewCert,
    NewDomain,
    OwnedDomain,
    Search,
)
from Watchman.tools import run_alerts, run_searches

User = get_user_model()


def no_lookups(test):
    # Matches are enriched with MX and website lookups; keep tests off the network
    for target in ("has_mx", "has_website"):
        patcher = mock.patch(f"Watchman.tools.{target}", return_value=False)
        patcher.start()
        test.addCleanup(patcher.stop)


def register(email, approve=False):
    """A user as they are after their first sign-in."""
    user = User.objects.create_user(email)
    member = onboarding.provision_user(user)
    if approve:
        onboarding.approve_client(member.client)
    user.refresh_from_db()
    return user, ClientUser.objects.get(user=user)


class EmailDomainTests(TestCase):
    def test_registrable_domain(self):
        self.assertEqual(registrable_domain("Mail.Corp.Example.co.uk"), "example.co.uk")
        self.assertEqual(registrable_domain("example.com"), "example.com")
        self.assertEqual(registrable_domain("localhost"), "")

    def test_business_address_gives_its_domain(self):
        self.assertEqual(business_domain("Jo@mail.acme.co.uk"), "acme.co.uk")

    def test_free_providers_are_refused(self):
        for email in ("jo@gmail.com", "jo@GMAIL.com", "jo@mail.yahoo.co.uk", "jo@mailinator.com"):
            with self.assertRaises(EmailDomainError, msg=email):
                business_domain(email)

    def test_unregistrable_domain_is_refused(self):
        with self.assertRaises(EmailDomainError):
            business_domain("jo@localhost")

    def test_rules_override_the_list(self):
        EmailDomainRule.objects.create(domain="Gmail.com", action="allow")
        EmailDomainRule.objects.create(domain="bigisp.example", action="block")
        self.assertFalse(is_free_email_domain("gmail.com"))
        self.assertTrue(is_free_email_domain("mail.bigisp.example"))
        self.assertEqual(business_domain("jo@gmail.com"), "gmail.com")

    def test_blocked_provider_is_still_called_a_provider(self):
        EmailDomainRule.objects.create(domain="gmail.com", action="block")
        with self.assertRaisesRegex(EmailDomainError, "personal email provider"):
            business_domain("jo@gmail.com")

    def test_more_specific_rule_wins(self):
        EmailDomainRule.objects.create(domain="uni.example", action="block")
        EmailDomainRule.objects.create(domain="staff.uni.example", action="allow")
        self.assertTrue(is_free_email_domain("students.uni.example"))
        self.assertFalse(is_free_email_domain("staff.uni.example"))

    @override_settings(SIGNUP_CHECK_MX=True)
    def test_domain_without_mail_is_refused(self):
        with mock.patch("dns.resolver.resolve", side_effect=dns.resolver.NXDOMAIN):
            with self.assertRaises(EmailDomainError):
                business_domain("jo@acme-typo.com", check_mx=True)
        # A lookup that fails on our side lets the address through
        with mock.patch("dns.resolver.resolve", side_effect=dns.resolver.LifetimeTimeout):
            self.assertEqual(business_domain("jo@acme.com", check_mx=True), "acme.com")


@override_settings(LOGIN_CODE_RESEND_SECONDS=0)
class SignupFlowTests(TestCase):
    def sign_in(self, email):
        self.client.post(reverse("accounts:login"), {"email": email})
        code = code_from_email(mail.outbox[-1])
        return self.client.post(reverse("accounts:verify"), {"code": code})

    def test_free_address_gets_no_code(self):
        response = self.client.post(reverse("accounts:login"), {"email": "jo@gmail.com"})
        self.assertContains(response, "personal email provider")
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(LoginCode.objects.filter(expires_at__gt=timezone.now()).exists())

    @override_settings(SIGNUP_CHECK_MX=True, LOGIN_CODE_MAX_PER_HOUR_PER_IP=3)
    def test_refused_sign_ups_count_towards_the_limit_before_dns(self):
        with mock.patch("dns.resolver.resolve", side_effect=dns.resolver.NXDOMAIN) as resolve:
            for n in range(3):
                response = self.client.post(reverse("accounts:login"), {"email": f"x@nomail{n}.com"})
                self.assertContains(response, "doesn&#x27;t accept email")
            response = self.client.post(reverse("accounts:login"), {"email": "x@nomail9.com"})
        self.assertContains(response, "from your network")
        self.assertEqual(resolve.call_count, 3)

    def test_retrying_a_refused_address_shows_the_reason_again(self):
        self.client.post(reverse("accounts:login"), {"email": "jo@gmail.com"})
        response = self.client.post(reverse("accounts:login"), {"email": "jo@gmail.com"})
        self.assertContains(response, "personal email provider")

    def test_existing_user_at_free_address_still_signs_in(self):
        User.objects.create_superuser("boss@gmail.com")
        response = self.client.post(reverse("accounts:login"), {"email": "boss@gmail.com"})
        self.assertRedirects(response, reverse("accounts:verify"))
        self.assertEqual(len(mail.outbox), 1)

    def test_first_sign_in_creates_pending_client_and_tells_admins(self):
        User.objects.create_superuser("root@watchman.example")
        self.sign_in("jo@mail.acme.com")

        client = Client.objects.get(domain="acme.com")
        self.assertEqual(client.name, "acme.com")
        self.assertFalse(client.is_active)
        self.assertTrue(client.is_pending)
        self.assertTrue(client.is_verified)
        member = ClientUser.objects.get(user__email="jo@mail.acme.com")
        self.assertTrue(member.is_admin)
        # Nothing is monitored yet
        self.assertFalse(Search.objects.exists())

        notice = mail.outbox[-1]
        self.assertEqual(notice.to, ["root@watchman.example"])
        self.assertIn("acme.com is waiting for approval", notice.subject)
        self.assertIn(f"/admin/Watchman/client/{client.id}/change/", notice.body)

        response = self.client.get("/", follow=True)
        self.assertContains(response, "acme.com is waiting for approval")

    def test_coworker_waits_for_client_admin(self):
        admin, _ = register("jo@acme.com", approve=True)
        mail.outbox.clear()
        self.sign_in("sam@acme.com")

        self.assertEqual(Client.objects.count(), 1)
        member = ClientUser.objects.get(user__email="sam@acme.com")
        self.assertFalse(member.is_approved)
        self.assertEqual(member.user.user_type, "client")
        notice = mail.outbox[-1]
        self.assertEqual(notice.to, ["jo@acme.com"])
        self.assertIn("sam@acme.com asked to join", notice.subject)

        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Waiting for your team")
        # No data pages until approved
        self.assertRedirects(self.client.get(reverse("team")), reverse("dashboard"))
        self.assertRedirects(self.client.get(reverse("new_certs")), reverse("dashboard"))
        self.assertEqual(self.client.get("/api/hits/").status_code, 403)
        self.assertEqual(self.client.get("/api/search/?search_type=new_cert&value=a").status_code, 403)

    @override_settings(SIGNUP_REQUIRES_APPROVAL=False)
    def test_approval_can_be_switched_off(self):
        self.sign_in("jo@acme.com")
        client = Client.objects.get(domain="acme.com")
        self.assertTrue(client.is_active)
        self.assertTrue(Search.objects.filter(client=client, method="brand").exists())

    def test_staff_get_no_client(self):
        staff = User.objects.create_superuser("root@acme.com")
        self.assertIsNone(onboarding.provision_user(staff))
        self.assertFalse(Client.objects.exists())

    def test_landing_page_for_visitors(self):
        response = self.client.get("/")
        self.assertContains(response, "Monitor my domain")
        self.assertContains(response, reverse("accounts:login"))


class ApprovalTests(TestCase):
    def test_approving_a_client_starts_monitoring(self):
        user, member = register("jo@acme.co.uk")
        mail.outbox.clear()
        onboarding.approve_client(member.client)

        client = Client.objects.get(pk=member.client.pk)
        self.assertTrue(client.is_active)
        self.assertIsNotNone(client.approved_at)
        search = Search.objects.get(client=client)
        self.assertEqual((search.method, search.criteria, search.database), ("brand", "acme", "all"))
        self.assertIsNone(search.backfilled_at)
        self.assertEqual(
            list(AlertConfig.objects.filter(client=client).values_list("alert_type", flat=True)),
            ["emailDigest"],
        )
        self.assertEqual([m.to for m in mail.outbox], [["jo@acme.co.uk"]])
        self.assertIn("now monitoring acme.co.uk", mail.outbox[0].subject)

        # Approving again changes nothing and sends nothing
        onboarding.approve_client(client)
        self.assertEqual(Search.objects.count(), 1)
        self.assertEqual(AlertConfig.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_admin_action_and_checkbox_approve(self):
        root = User.objects.create_superuser("root@watchman.example")
        _, first = register("jo@acme.com")
        _, second = register("al@globex.com")
        self.client.force_login(root)

        response = self.client.get("/admin/Watchman/client/?approval=pending")
        self.assertContains(response, "acme.com")
        self.client.post(
            "/admin/Watchman/client/",
            {"action": "approve", "_selected_action": [first.client.pk]},
        )
        first.client.refresh_from_db()
        self.assertTrue(first.client.is_active)
        self.assertEqual(first.client.approved_by, root)
        self.assertTrue(Search.objects.filter(client=first.client).exists())

        self.client.post(
            f"/admin/Watchman/client/{second.client.pk}/change/",
            {"name": "globex.com", "domain": "globex.com", "is_active": "on", "is_verified": "on",
             "max_seats": 5, "created_0": "2026-12-01", "created_1": "00:00:00"},
        )
        second.client.refresh_from_db()
        self.assertTrue(second.client.is_active)
        self.assertTrue(Search.objects.filter(client=second.client).exists())

    def test_member_approval_respects_seats(self):
        _, admin = register("jo@acme.com", approve=True)
        Client.objects.filter(pk=admin.client.pk).update(max_seats=2)
        _, sam = register("sam@acme.com")
        _, kim = register("kim@acme.com")
        mail.outbox.clear()

        onboarding.approve_member(sam, approved_by=admin.user)
        self.assertTrue(ClientUser.objects.get(pk=sam.pk).is_approved)
        self.assertEqual(mail.outbox[-1].to, ["sam@acme.com"])
        with self.assertRaises(onboarding.SeatLimitError):
            onboarding.approve_member(kim, approved_by=admin.user)

    def test_seat_limit_holds_for_an_approval_loaded_earlier(self):
        # The lock itself needs a database that has row locks (Postgres); this
        # checks the count is taken inside it, not from the loaded copy
        _, admin = register("jo@acme.com", approve=True)
        Client.objects.filter(pk=admin.client.pk).update(max_seats=2)
        _, sam = register("sam@acme.com")
        _, kim = register("kim@acme.com")
        stale_kim = ClientUser.objects.select_related("client").get(pk=kim.pk)
        onboarding.approve_member(sam)
        with self.assertRaises(onboarding.SeatLimitError):
            onboarding.approve_member(stale_kim)

    def test_client_named_after_the_domain_but_watching_another_is_left_alone(self):
        other = Client.objects.create(name="acme.com", domain="acme-corp.com")
        user, member = register("bob@acme.com")
        self.assertNotEqual(member.client, other)
        self.assertEqual((member.client.name, member.client.domain), ("acme.com (2)", "acme.com"))
        self.assertTrue(member.is_approved)
        self.assertEqual(user.user_type, "clientAdmin")

    def test_client_set_up_by_hand_is_not_handed_to_the_first_arrival(self):
        root = User.objects.create_superuser("root@watchman.example")
        client = Client.objects.create(name="Acme Inc", domain="acme.com", is_active=True)
        mail.outbox.clear()
        user, member = register("jo@acme.com")
        self.assertEqual(member.client, client)
        self.assertFalse(member.is_approved)
        self.assertEqual(user.user_type, "client")
        # No admin of its own, so the site's admins are asked
        self.assertEqual(mail.outbox[-1].to, ["root@watchman.example"])

        # Approved from the admin site, they become the client's admin
        self.client.force_login(root)
        self.client.post(
            "/admin/Watchman/clientuser/",
            {"action": "approve", "_selected_action": [member.pk]},
        )
        member.refresh_from_db()
        self.assertTrue(member.is_admin)

    def test_activating_a_client_set_up_by_hand_adds_nothing(self):
        client = Client.objects.create(name="Acme Inc", domain="acme.com")
        onboarding.approve_client(client)
        self.assertTrue(Client.objects.get(pk=client.pk).is_active)
        self.assertFalse(Search.objects.exists())
        self.assertFalse(AlertConfig.objects.exists())

    def test_return_link_stays_on_site(self):
        user, member = register("jo@acme.com", approve=True)
        match = Match.objects.create(
            domain="acme.net", client=member.client, search=Search.objects.get(client=member.client)
        )
        self.client.force_login(user)
        response = self.client.post(
            reverse("match_action", args=[match.id]),
            {"action": "reviewed", "return": "https://evil.example/"},
        )
        self.assertRedirects(response, reverse("dashboard"))
        response = self.client.post(
            reverse("match_action", args=[match.id]),
            {"action": "reviewed", "return": "/dashboard/?show=all"},
        )
        self.assertRedirects(response, "/dashboard/?show=all")


class DashboardTests(TestCase):
    def setUp(self):
        self.user, self.member = register("jo@acme.com", approve=True)
        self.org = self.member.client
        self.search = Search.objects.get(client=self.org)
        self.match = Match.objects.create(
            domain="acme-login.net", client=self.org, search=self.search, reason="contains"
        )
        _, other = register("al@globex.com", approve=True)
        self.other_match = Match.objects.create(
            domain="globex-pay.com", client=other.client, search=Search.objects.get(client=other.client)
        )
        self.client.force_login(self.user)

    def test_shows_only_own_matches(self):
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "acme-login.net")
        self.assertContains(response, "appear after the next daily run")
        self.assertNotContains(response, "globex-pay.com")

    def test_cannot_act_on_another_clients_match(self):
        response = self.client.post(
            reverse("match_action", args=[self.other_match.id]), {"action": "fp"}
        )
        self.assertEqual(response.status_code, 404)
        self.other_match.refresh_from_db()
        self.assertFalse(self.other_match.is_fp)

    def test_false_positive_and_reopen(self):
        self.client.post(reverse("match_action", args=[self.match.id]), {"action": "fp"})
        self.match.refresh_from_db()
        self.assertTrue(self.match.is_fp)
        row = "<code>acme-login.net</code>"
        self.assertNotContains(self.client.get(reverse("dashboard")), row)
        self.assertContains(self.client.get(reverse("dashboard") + "?show=dismissed"), row)
        self.client.post(reverse("match_action", args=[self.match.id]), {"action": "reopen"})
        self.match.refresh_from_db()
        self.assertFalse(self.match.is_fp)

    def test_this_is_ours_dismisses_the_whole_domain(self):
        sub = Match.objects.create(domain="www.acme-login.net", client=self.org, search=self.search)
        self.client.post(reverse("match_action", args=[sub.id]), {"action": "ours"})
        owned = OwnedDomain.objects.get(client=self.org)
        self.assertEqual(owned.domain, "acme-login.net")
        self.assertEqual(Match.objects.filter(client=self.org, is_ignored=True).count(), 2)

        self.client.post(reverse("owned_domain_remove", args=[owned.id]))
        self.assertFalse(OwnedDomain.objects.exists())
        self.assertEqual(Match.objects.filter(client=self.org, is_ignored=True).count(), 0)

    def test_only_the_admin_can_change_the_teams_domains(self):
        coworker, membership = register("bo@acme.com")
        onboarding.approve_member(membership)
        owned = OwnedDomain.objects.create(client=self.org, domain="acme-shop.net")
        self.client.force_login(coworker)
        page = self.client.get(reverse("dashboard"))
        self.assertNotContains(page, "This is ours")
        self.assertNotContains(page, reverse("owned_domain_remove", args=[owned.id]))
        self.client.post(reverse("match_action", args=[self.match.id]), {"action": "ours"})
        self.client.post(reverse("owned_domain_remove", args=[owned.id]))
        self.match.refresh_from_db()
        self.assertFalse(self.match.is_ignored)
        self.assertEqual(
            list(OwnedDomain.objects.values_list("domain", flat=True)), ["acme-shop.net"]
        )
        # They can still dismiss a single match
        self.client.post(reverse("match_action", args=[self.match.id]), {"action": "fp"})
        self.match.refresh_from_db()
        self.assertTrue(self.match.is_fp)

    def test_removing_a_domain_keeps_matches_another_one_covers(self):
        shop = Match.objects.create(
            domain="shop.acme-login.net", client=self.org, search=self.search, is_ignored=True
        )
        Match.objects.filter(pk=self.match.pk).update(is_ignored=True)
        parent = OwnedDomain.objects.create(client=self.org, domain="acme-login.net")
        OwnedDomain.objects.create(client=self.org, domain="shop.acme-login.net")
        self.client.post(reverse("owned_domain_remove", args=[parent.id]))
        self.match.refresh_from_db()
        shop.refresh_from_db()
        self.assertFalse(self.match.is_ignored)
        self.assertTrue(shop.is_ignored)

    def test_team_admin_approves_and_removes(self):
        _, sam = register("sam@acme.com")
        response = self.client.get(reverse("team"))
        self.assertContains(response, "sam@acme.com")
        self.client.post(reverse("team_action", args=[sam.id]), {"action": "approve"})
        self.assertTrue(ClientUser.objects.get(pk=sam.pk).is_approved)

        # A member who isn't the admin can't manage the team
        self.client.force_login(sam.user)
        self.client.post(reverse("team_action", args=[self.member.id]), {"action": "remove"})
        self.assertTrue(ClientUser.objects.filter(pk=self.member.pk).exists())

        self.client.force_login(self.user)
        self.client.post(reverse("team_action", args=[self.member.id]), {"action": "remove"})
        self.assertTrue(ClientUser.objects.filter(pk=self.member.pk).exists())
        self.client.post(reverse("team_action", args=[sam.id]), {"action": "remove"})
        sam.refresh_from_db()
        self.assertFalse(sam.is_approved)
        self.assertTrue(sam.is_declined)

    def test_declined_request_stays_declined(self):
        sam_user, sam = register("sam@acme.com")
        self.client.post(reverse("team_action", args=[sam.id]), {"action": "remove"})
        mail.outbox.clear()
        theirs = self.client_class()
        theirs.force_login(sam_user)
        for _ in range(2):
            response = theirs.get(reverse("dashboard"))
            self.assertContains(response, "Your request wasn't approved")
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(ClientUser.objects.filter(user=sam_user).count(), 1)
        # Not counted as waiting, but the admin can change their mind
        self.assertNotContains(self.client.get(reverse("dashboard")), "asked to join")
        response = self.client.get(reverse("team"))
        self.assertContains(response, "Declined or removed")
        self.client.post(reverse("team_action", args=[sam.id]), {"action": "approve"})
        sam.refresh_from_db()
        self.assertTrue(sam.is_approved)
        self.assertIsNone(sam.declined_at)
        self.assertContains(theirs.get(reverse("dashboard")), "acme-login.net")

    def test_removed_member_loses_access(self):
        sam_user, sam = register("sam@acme.com")
        onboarding.approve_member(sam)
        theirs = self.client_class()
        theirs.force_login(sam_user)
        self.assertContains(theirs.get(reverse("dashboard")), "acme-login.net")
        self.client.post(reverse("team_action", args=[sam.id]), {"action": "remove"})
        self.assertNotContains(theirs.get(reverse("dashboard")), "acme-login.net")
        self.assertEqual(theirs.get("/api/hits/").status_code, 403)
        self.assertEqual(theirs.get(reverse("team")).status_code, 302)

    def test_removed_admin_comes_back_as_a_plain_member(self):
        sam_user, sam = register("sam@acme.com")
        onboarding.approve_member(sam)
        User.objects.filter(pk=sam_user.pk).update(user_type="clientAdmin")
        self.client.post(reverse("team_action", args=[sam.id]), {"action": "remove"})
        sam_user.refresh_from_db()
        self.assertEqual(sam_user.user_type, "client")
        self.client.post(reverse("team_action", args=[sam.id]), {"action": "approve"})
        self.assertFalse(ClientUser.objects.get(pk=sam.pk).is_admin)

    def test_deleted_membership_takes_admin_rights_with_it(self):
        self.member.delete()
        self.user.refresh_from_db()
        self.assertEqual(self.user.user_type, "client")

    def test_cannot_manage_another_clients_member(self):
        other = ClientUser.objects.get(user__email="al@globex.com")
        response = self.client.post(reverse("team_action", args=[other.id]), {"action": "remove"})
        self.assertEqual(response.status_code, 404)

    def test_alert_settings(self):
        response = self.client.post(
            reverse("alerts"), {"slack_webhook": "https://evil.example/hook"}
        )
        self.assertContains(response, "starts with https://hooks.slack.com/")
        self.assertFalse(AlertConfig.objects.filter(alert_type="slackWebhook").exists())

        hook = "https://hooks.slack.com/services/T0/B0/x"
        self.client.post(reverse("alerts"), {"slack_webhook": hook})
        config = AlertConfig.objects.get(client=self.org, alert_type="slackWebhook")
        self.assertEqual(config.settings, {"webhook": hook})
        # The unticked box turned this user's digest off
        self.assertFalse(ClientUser.objects.get(pk=self.member.pk).email_alerts)

        self.client.post(reverse("alerts"), {"email_alerts": "on", "slack_webhook": ""})
        self.assertFalse(AlertConfig.objects.filter(alert_type="slackWebhook").exists())
        self.assertTrue(ClientUser.objects.get(pk=self.member.pk).email_alerts)

    def test_member_cannot_set_slack(self):
        _, sam = register("sam@acme.com")
        onboarding.approve_member(sam)
        self.client.force_login(sam.user)
        self.assertNotContains(self.client.get(reverse("alerts")), "Slack incoming webhook")
        self.client.post(
            reverse("alerts"), {"slack_webhook": "https://hooks.slack.com/services/T0/B0/x"}
        )
        self.assertFalse(AlertConfig.objects.filter(alert_type="slackWebhook").exists())

    def test_staff_dashboard_lists_pending_clients(self):
        register("new@initech.com")
        self.client.force_login(User.objects.create_superuser("root@watchman.example"))
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "initech.com")
        self.assertNotContains(response, "globex.com")


class BrandMatcherTests(TestCase):
    def check(self, name, label="example", own=("example.com",)):
        return BrandMatcher(label, own).check(name)

    def test_label(self):
        self.assertEqual(brand_label("example.co.uk"), "example")

    def test_own_names_never_match(self):
        for name in ("example.com", "www.example.com", "*.mail.example.com"):
            self.assertIsNone(self.check(name), name)

    def test_same_name(self):
        for name in ("example.net", "www.example.co.uk", "*.example.shop"):
            self.assertEqual(self.check(name), "same name", name)

    def test_lookalike(self):
        # Lookalike characters, hyphens, then one edit
        for name in ("examp1e.org", "ex-ample.io", "ex\u0430mple.com", "xn--exmple-cua.com",
                     "exampel.com", "exmple.net", "examples.dev", "exampla.com"):
            self.assertEqual(self.check(name), "lookalike", name)

    def test_contains(self):
        for name in ("example-login.com", "secure.example.com.evil.net", "*.myexampleshop.xyz"):
            self.assertEqual(self.check(name), "contains", name)

    def test_lookalike_in_subdomain(self):
        for name in ("examp1e.evil.com", "login.exampel.netlify.app",
                     "ex\u0430mple.secure-login.net", "examp1e.azurewebsites.net"):
            self.assertEqual(self.check(name), "lookalike", name)
        # The real brand on a hosting platform is its own name there
        self.assertEqual(self.check("example.azurewebsites.net"), "same name")
        self.assertEqual(self.check("example.evil.com"), "contains")

    def test_short_labels_are_not_looked_for_in_subdomains(self):
        self.assertIsNone(self.check("ibm.example.org", label="ibm", own=("ibm.com",)))

    def test_hosting_platform_names_belong_to_their_customer(self):
        self.assertEqual(registrable_domain("login.examplecorp.web.app"), "examplecorp.web.app")
        self.assertIsNone(self.check("www.example.github.io", own=("example.github.io",)))

    def test_unrelated(self):
        for name in ("sample.com", "temple.org", "localhost", "exams.com", "www.sample.com"):
            self.assertIsNone(self.check(name), name)

    def test_short_labels_only_match_exactly(self):
        self.assertEqual(self.check("ibm.net", label="ibm", own=("ibm.com",)), "same name")
        self.assertIsNone(self.check("ibn.com", label="ibm", own=("ibm.com",)))
        self.assertIsNone(self.check("ibmcloud.net", label="ibm", own=("ibm.com",)))

    def test_long_labels_allow_two_edits(self):
        self.assertEqual(
            self.check("micorsotf.com", label="microsoft", own=("microsoft.com",)), "lookalike"
        )


class SearchRunTests(TestCase):
    def setUp(self):
        no_lookups(self)
        for name in ("acme.net", "acmee.org", "unrelated.com"):
            NewDomain.objects.create(domain=name, tld=name.rsplit(".", 1)[-1])
        for name in ("login.acme.com", "acme.com.evil.net"):
            NewCert.objects.create(name=name, tld=name.rsplit(".", 1)[-1])

    def matches(self, client=None):
        found = Match.objects.all()
        if client:
            found = found.filter(client=client)
        return sorted(found.values_list("domain", "reason"))

    def test_pending_client_is_not_searched(self):
        _, member = register("jo@acme.com")
        Search.objects.create(client=member.client, method="brand", criteria="acme")
        run_searches()
        self.assertEqual(Match.objects.count(), 0)

    def test_backfill_then_only_new_names(self):
        _, member = register("jo@acme.com", approve=True)
        run_searches()
        # acme is four letters, so only the same name and names under other
        # domains match; the client's own cert is left out
        self.assertEqual(self.matches(), [("acme.net", "same name")])
        search = Search.objects.get(client=member.client)
        self.assertIsNotNone(search.backfilled_at)

        # The next run marks what exists as processed and finds only new names
        NewDomain.objects.create(domain="acme.shop", tld="shop")
        with mock.patch("Watchman.tools.SearchRun.search", autospec=True) as searched:
            run_searches()
        seen = [name for call in searched.call_args_list for name in call.args[1]]
        self.assertIn("acme.shop", seen)
        run_searches()
        self.assertFalse(NewDomain.objects.filter(is_processed=False).exists())
        self.assertFalse(NewCert.objects.filter(is_processed=False).exists())
        with mock.patch("Watchman.tools.SearchRun.search", autospec=True) as searched:
            run_searches()
        searched.assert_not_called()

    def test_longer_label_matches_inside_names(self):
        NewCert.objects.create(name="globex.com.evil.net", tld="net")
        NewDomain.objects.create(domain="globex-pay.com", tld="com")
        NewDomain.objects.create(domain="g1obex.org", tld="org")
        _, member = register("al@globex.com", approve=True)
        run_searches()
        self.assertEqual(
            self.matches(member.client),
            [("g1obex.org", "lookalike"), ("globex-pay.com", "contains"), ("globex.com.evil.net", "contains")],
        )

    def test_owned_domains_are_left_out(self):
        _, member = register("jo@acme.com", approve=True)
        OwnedDomain.objects.create(client=member.client, domain="acme.net")
        run_searches()
        self.assertEqual(self.matches(), [])

    def test_clearing_backfill_runs_a_search_again(self):
        _, member = register("jo@acme.com", approve=True)
        # The backfill, then the pass that marks the names processed
        run_searches()
        run_searches()
        Match.objects.all().delete()
        run_searches()
        self.assertEqual(Match.objects.count(), 0)
        Search.objects.update(backfilled_at=None)
        run_searches()
        self.assertEqual(self.matches(), [("acme.net", "same name")])

    def test_existing_search_types_still_run(self):
        org = Client.objects.create(name="Old", domain="old.example", is_active=True)
        Search.objects.create(
            client=org, method="substring", criteria="acme", database="newdomains",
            backfilled_at=timezone.now(),
        )
        run_searches()
        self.assertEqual(
            sorted(Match.objects.values_list("domain", flat=True)),
            ["acme.com.evil.net", "acme.net", "acmee.org", "login.acme.com"],
        )


class MailCheckTests(TestCase):
    def lookups(self, **records):
        # records: "MX"/"A"/"AAAA" -> an answer, or an exception to raise
        def resolve(domain, record, lifetime=None):
            result = records.get(record, dns.resolver.NoAnswer)
            if isinstance(result, type) and issubclass(result, Exception):
                raise result
            return result

        return mock.patch("dns.resolver.resolve", side_effect=resolve)

    def mx(self, *exchanges):
        return [mock.Mock(exchange=e) for e in exchanges]

    def test_mx_record(self):
        with self.lookups(MX=self.mx("mail.acme.com.")):
            self.assertTrue(accepts_mail("acme.com"))

    def test_no_mx_but_an_address(self):
        with self.lookups(A=["192.0.2.1"]):
            self.assertTrue(accepts_mail("acme.com"))
        with self.lookups(AAAA=["2001:db8::1"]):
            self.assertTrue(accepts_mail("acme.com"))

    def test_no_mx_and_no_address(self):
        with self.lookups():
            self.assertFalse(accepts_mail("acme.com"))

    def test_null_mx(self):
        with self.lookups(MX=self.mx("."), A=["192.0.2.1"]):
            self.assertFalse(accepts_mail("acme.com"))

    def test_no_such_domain(self):
        with self.lookups(MX=dns.resolver.NXDOMAIN, A=["192.0.2.1"]):
            self.assertFalse(accepts_mail("acme.com"))

    def test_failed_address_lookup_lets_it_through(self):
        with self.lookups(A=dns.resolver.LifetimeTimeout):
            self.assertTrue(accepts_mail("acme.com"))


class RejectionTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("root@watchman.example")
        self.user, self.member = register("pat@pestco.com")
        self.client.force_login(self.user)

    def test_turned_down_sign_up_is_not_set_up_again(self):
        onboarding.reject_client(self.member.client, rejected_by=self.admin)
        mail.outbox.clear()
        for _ in range(2):
            response = self.client.get(reverse("dashboard"))
            self.assertContains(response, "aren't being accepted")
            self.assertNotContains(response, "No company on this account")
        self.assertFalse(Client.objects.filter(domain="pestco.com").exists())
        self.assertEqual(len(mail.outbox), 0)
        rule = EmailDomainRule.objects.get(domain="pestco.com")
        self.assertEqual(rule.action, EmailDomainRule.BLOCK)
        self.user.refresh_from_db()
        self.assertEqual(self.user.user_type, "client")
        self.assertIn("root@watchman.example", rule.note)
        # Nobody new from the domain can register either
        with self.assertRaisesRegex(EmailDomainError, "aren't being accepted"):
            business_domain("sam@mail.pestco.com")
        with override_settings(SIGNUP_CHECK_MX=False):
            response = self.client_class().post(
                reverse("accounts:login"), {"email": "sam@pestco.com"}
            )
        self.assertContains(response, "Sign-ups from pestco.com aren&#x27;t being accepted.")
        self.assertNotContains(response, "personal email provider")

    def test_removing_the_rule_lets_the_domain_back_in(self):
        onboarding.reject_client(self.member.client)
        EmailDomainRule.objects.all().delete()
        self.client.get(reverse("dashboard"))
        self.assertTrue(Client.objects.filter(domain="pestco.com").exists())

    def test_admin_action_only_turns_down_pending_sign_ups(self):
        _, live = register("jo@acme.com", approve=True)
        self.client.force_login(self.admin)
        response = self.client.post(
            "/admin/Watchman/client/",
            {"action": "reject", "_selected_action": [self.member.client.pk, live.client.pk]},
            follow=True,
        )
        self.assertContains(response, "Turned down 1 sign-up.")
        self.assertContains(response, "waiting for approval")
        self.assertEqual(list(Client.objects.values_list("domain", flat=True)), ["acme.com"])
        self.assertFalse(EmailDomainRule.objects.filter(domain="acme.com").exists())


class SiteAdminDeclineTests(TestCase):
    """A client with no admin of its own: the site's admins answer requests
    to join, in the Django admin."""

    def setUp(self):
        self.root = User.objects.create_superuser("root@watchman.example")
        Client.objects.create(name="Handmade", domain="handmade.com", is_active=True)
        self.user = User.objects.create_user("x@handmade.com")
        self.theirs = self.client_class()
        self.theirs.force_login(self.user)
        self.theirs.get(reverse("dashboard"))
        self.request = ClientUser.objects.get(user=self.user)
        self.client.force_login(self.root)

    def test_request_goes_to_the_site_admins_with_both_actions_named(self):
        self.assertEqual(mail.outbox[-1].to, ["root@watchman.example"])
        self.assertIn("Decline or remove selected memberships", mail.outbox[-1].body)

    def test_declined_in_the_admin_stays_declined(self):
        mail.outbox.clear()
        response = self.client.post(
            "/admin/Watchman/clientuser/",
            {"action": "decline", "_selected_action": [self.request.pk]},
            follow=True,
        )
        self.assertContains(response, "Declined 1 membership.")
        for _ in range(2):
            self.assertContains(
                self.theirs.get(reverse("dashboard")), "Your request wasn't approved"
            )
        self.assertEqual(ClientUser.objects.filter(user=self.user).count(), 1)
        self.assertEqual(len(mail.outbox), 0)
        # Gone from the staff dashboard's count, and from the list it links to
        page = self.client.get(reverse("dashboard"))
        self.assertNotContains(page, "coworker request")
        listed = self.client.get(
            "/admin/Watchman/clientuser/?is_approved__exact=0&declined_at__isempty=1"
        )
        self.assertEqual(listed.status_code, 200)
        self.assertNotContains(listed, "x@handmade.com")

    def test_staff_dashboard_links_to_waiting_requests_only(self):
        page = self.client.get(reverse("dashboard"))
        self.assertContains(page, "1 coworker request")
        self.assertContains(page, "is_approved__exact=0&amp;declined_at__isempty=1")
        listed = self.client.get(
            "/admin/Watchman/clientuser/?is_approved__exact=0&declined_at__isempty=1"
        )
        self.assertContains(listed, "x@handmade.com")


class ReactivationTests(TestCase):
    """A client or search that was switched off reads what it missed."""

    def setUp(self):
        no_lookups(self)
        _, self.member = register("jo@examplecorp.com", approve=True)
        # Another client keeps the incremental runs going meanwhile
        register("al@othercorp.com", approve=True)
        run_searches()
        self.client_ = self.member.client
        self.search = Search.objects.get(client=self.client_)

    def found(self):
        return list(Match.objects.filter(client=self.client_).values_list("domain", flat=True))

    def arrives_and_is_processed(self, name):
        NewDomain.objects.create(domain=name, tld="com")
        run_searches()
        self.assertTrue(NewDomain.objects.get(domain=name).is_processed)
        self.assertEqual(self.found(), [])

    def test_client_approved_again_after_being_stopped(self):
        Client.objects.filter(pk=self.client_.pk).update(is_active=False)
        self.arrives_and_is_processed("examplecorp-login.com")
        self.client_.refresh_from_db()
        onboarding.approve_client(self.client_)
        run_searches()
        self.assertEqual(self.found(), ["examplecorp-login.com"])

    def test_client_ticked_active_again_in_the_admin(self):
        admin = User.objects.create_superuser("root@watchman.example")
        self.client.force_login(admin)
        url = f"/admin/Watchman/client/{self.client_.pk}/change/"
        data = {"name": self.client_.name, "domain": self.client_.domain, "max_seats": 5,
                "is_verified": "on", "created_0": "2026-12-01", "created_1": "00:00:00"}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.client_.refresh_from_db()
        self.assertFalse(self.client_.is_active)
        self.arrives_and_is_processed("examplecorp-login.com")
        self.assertEqual(self.client.post(url, {**data, "is_active": "on"}).status_code, 302)
        run_searches()
        self.assertEqual(self.found(), ["examplecorp-login.com"])

    def test_approving_an_active_client_again_does_not_start_over(self):
        onboarding.approve_client(self.client_)
        self.search.refresh_from_db()
        self.assertIsNotNone(self.search.backfilled_at)

    def test_search_switched_back_on_in_the_admin(self):
        admin = User.objects.create_superuser("root@watchman.example")
        self.client.force_login(admin)
        Search.objects.filter(pk=self.search.pk).update(is_active=False)
        self.arrives_and_is_processed("examplecorp-login.com")
        response = self.client.get(f"/admin/Watchman/search/{self.search.pk}/change/")
        form = response.context["adminform"].form
        data = {k: v for k, v in form.initial.items() if v not in (None, False)}
        for name, field in form.fields.items():
            if hasattr(field.widget, "widgets"):  # split date and time
                value = data.pop(name, None)
                if value:
                    data[f"{name}_0"] = value.strftime("%Y-%m-%d")
                    data[f"{name}_1"] = value.strftime("%H:%M:%S")
        data["is_active"] = "on"
        response = self.client.post(f"/admin/Watchman/search/{self.search.pk}/change/", data)
        self.assertEqual(response.status_code, 302, getattr(response, "context", None) and response.context["adminform"].form.errors)
        run_searches()
        self.assertEqual(self.found(), ["examplecorp-login.com"])


class HitsApiTests(TestCase):
    def setUp(self):
        no_lookups(self)
        self.user, self.member = register("jo@examplecorp.com", approve=True)
        NewDomain.objects.create(domain="examplecorp-login.com", tld="com")
        run_searches()

    def test_member_cannot_spend_virustotal_lookups(self):
        self.client.force_login(self.user)
        with mock.patch("Watchman.views.VT") as vt:
            response = self.client.get("/api/hits/?enrich=1")
        hit = response.json()["hits"][0]
        self.assertEqual(hit["domain"], "examplecorp-login.com")
        vt.return_value.lookup_domain.assert_not_called()
        self.assertNotIn("enrichments", hit)
        self.assertNotIn("edit_link", hit)

    def test_staff_can_enrich(self):
        self.client.force_login(User.objects.create_superuser("root@watchman.example"))
        with mock.patch("Watchman.views.VT") as vt:
            vt.return_value.lookup_domain.return_value = {"ok": True}
            response = self.client.get("/api/hits/?enrich=1")
        hit = response.json()["hits"][0]
        self.assertEqual(hit["enrichments"], {"virustotal": {"ok": True}})
        self.assertIn("/admin/Watchman/match/", hit["edit_link"])


class DigestTests(TestCase):
    def setUp(self):
        self.user, self.member = register("jo@acme.com", approve=True)
        self.org = self.member.client
        self.search = Search.objects.get(client=self.org)
        mail.outbox.clear()

    def add(self, domain, **kwargs):
        return Match.objects.create(domain=domain, client=self.org, search=self.search, **kwargs)

    def test_one_email_lists_new_matches(self):
        self.add("acme.net", reason="same name", has_mx=True)
        self.add("acmee.org", reason="lookalike")
        self.add("acme-ours.com", is_ignored=True)
        with mock.patch("Watchman.tools.build_message") as build_message:
            run_alerts()
        build_message.assert_not_called()

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["jo@acme.com"])
        self.assertIn("2 new lookalikes of acme.com", message.subject)
        self.assertIn("acme.net  (same name)  [receives email]", message.body)
        self.assertIn("acmee.org", message.body)
        self.assertNotIn("acme-ours.com", message.body)
        self.assertEqual(Match.objects.filter(has_alerted=True).count(), 2)

        run_alerts()
        self.assertEqual(len(mail.outbox), 1)

    def test_goes_to_approved_members_who_want_it(self):
        _, sam = register("sam@acme.com")
        onboarding.approve_member(sam)
        _, kim = register("kim@acme.com")
        self.member.email_alerts = False
        self.member.save()
        mail.outbox.clear()
        self.add("acme.net")
        run_alerts()
        self.assertEqual([m.to for m in mail.outbox], [["sam@acme.com"]])

    def test_nothing_sent_while_client_is_off(self):
        Client.objects.filter(pk=self.org.pk).update(is_active=False)
        self.add("acme.net")
        run_alerts()
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(Match.objects.get().has_alerted)

    def test_failed_digest_is_sent_again_next_run(self):
        self.add("acme.net")
        with mock.patch("Watchman.tools.send_mail", side_effect=OSError("SMTP down")):
            run_alerts()
        self.assertFalse(Match.objects.get().has_alerted)
        run_alerts()
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(Match.objects.get().has_alerted)

    def test_broken_slack_webhook_does_not_stop_other_clients(self):
        AlertConfig.objects.create(
            client=self.org, alert_type="slackWebhook",
            settings={"webhook": "https://hooks.slack.com/services/revoked"},
        )
        _, other = register("ann@initech.com", approve=True)
        broken = self.add("acme.net")
        fine = Match.objects.create(
            domain="initech.net", client=other.client,
            search=Search.objects.get(client=other.client),
        )
        mail.outbox.clear()
        with mock.patch("Watchman.tools.build_message", return_value=("m", [])), \
                mock.patch("Watchman.tools.sendSlackWebhook", side_effect=AssertionError):
            run_alerts()
        broken.refresh_from_db()
        fine.refresh_from_db()
        self.assertFalse(broken.has_alerted)
        self.assertTrue(fine.has_alerted)
        self.assertEqual([m.to for m in mail.outbox], [["ann@initech.com"]])


class LoginCodeCommandTests(TestCase):
    def test_signs_in_with_a_printed_code_while_mail_is_down(self):
        User.objects.create_user("jo@acme.com")
        with mock.patch("accounts.views.send_mail", side_effect=OSError("SMTP down")):
            response = self.client.post(
                reverse("accounts:login"), {"email": "jo@acme.com"}, follow=True
            )
        self.assertContains(response, "couldn&#x27;t send the email")
        out = StringIO()
        call_command("login_code", "jo@acme.com", stdout=out)
        code = out.getvalue().split(": ")[1][:12]
        response = self.client.post(reverse("accounts:verify"), {"code": code})
        self.assertEqual(response.status_code, 302)
        self.assertIn("_auth_user_id", self.client.session)

    def test_prints_a_working_code(self):
        out = StringIO()
        call_command("login_code", "root@watchman.example", stdout=out)
        code = out.getvalue().split(": ")[1][:12]
        self.assertTrue(LoginCode.verify("root@watchman.example", code))
        self.assertEqual(len(mail.outbox), 0)


class MigrationTests(TransactionTestCase):
    """0043 must leave what was being monitored running."""

    def test_existing_clients_and_searches_keep_running(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor

        before = [("Watchman", "0042_ct_logs_and_new_certs"), ("accounts", "0002_passwordless_email_login")]
        executor = MigrationExecutor(connection)
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        OldClient = apps.get_model("Watchman", "Client")
        searched = OldClient.objects.create(name="Searched", domain="a.example")
        idle = OldClient.objects.create(name="Idle", domain="b.example")
        apps.get_model("Watchman", "Search").objects.create(
            client=searched, method="substring", criteria="a"
        )
        OldUser = apps.get_model("accounts", "CustomUser")
        user = OldUser.objects.create(email="u@a.example", password="x")
        apps.get_model("Watchman", "ClientUser").objects.create(user=user, client=searched)
        staff = OldUser.objects.create(email="s@b.example", password="x", is_staff=True)
        apps.get_model("Watchman", "ClientUser").objects.create(user=staff, client=idle)

        # 0043 is the one under test; the models used below need the rest too
        after = [("Watchman", "0044_clientuser_declined_at")]
        executor = MigrationExecutor(connection)
        executor.migrate(after)

        self.assertTrue(Client.objects.get(name="Searched").is_active)
        self.assertIsNotNone(Client.objects.get(name="Searched").approved_at)
        self.assertFalse(Client.objects.get(name="Idle").is_active)
        self.assertTrue(Client.objects.get(name="Idle").is_pending)
        self.assertTrue(ClientUser.objects.get(user__email="u@a.example").is_approved)
        # Each existing team gets an admin, but staff aren't turned into one
        self.assertEqual(User.objects.get(email="u@a.example").user_type, "clientAdmin")
        self.assertEqual(User.objects.get(email="s@b.example").user_type, "client")
        self.assertIsNotNone(Search.objects.get().backfilled_at)
