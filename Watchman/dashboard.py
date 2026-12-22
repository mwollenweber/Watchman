"""The pages a client's users see: their matches, team and alert settings.

Every view works from the signed-in user's own membership, so a user can
only ever read or change their own client's data.
"""

import logging
from datetime import timedelta
from functools import wraps

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods, require_POST

from accounts.email_domains import (
    DomainBlockedError,
    EmailDomainError,
    business_domain,
    registrable_domain,
)
from Watchman import onboarding
from Watchman.models import (
    AlertConfig,
    Client,
    ClientUser,
    CTLog,
    Match,
    NewCert,
    OwnedDomain,
    Search,
    ZoneList,
)

logger = logging.getLogger(__name__)

SLACK_WEBHOOK_PREFIX = "https://hooks.slack.com/"


def has_client_access(member):
    return bool(member and member.is_approved and member.client.is_active)


def member_required(view):
    """Signed in, approved by their client's admin, and the client itself
    approved. Anyone else goes to the dashboard, which says what they are
    waiting for. The view gets the membership as its second argument."""

    @login_required
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        member = onboarding.membership_for(request.user)
        if not has_client_access(member):
            return redirect("dashboard")
        return view(request, member, *args, **kwargs)

    return wrapper


def approved_required(view):
    """For the site-wide data pages (new certificates, new-domain files,
    search): staff, or a user with access to an approved client. Signing up
    alone doesn't open them."""

    @login_required
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_staff and not has_client_access(
            onboarding.membership_for(request.user)
        ):
            if request.path.startswith("/api/"):
                return JsonResponse(
                    {"status": "error", "error": "Your account is waiting for approval."},
                    status=403,
                )
            return redirect("dashboard")
        return view(request, *args, **kwargs)

    return wrapper


def landing_stats():
    # Numbers for the front page. Counted at most once an hour: the cert
    # table holds millions of rows.
    def compute():
        try:
            return {
                "zones": ZoneList.objects.filter(enabled=True).count(),
                "logs": CTLog.objects.filter(enabled=True, is_current=True).count(),
                "certs": NewCert.objects.filter(
                    created__gte=timezone.now() - timedelta(days=1)
                ).count(),
            }
        except Exception:
            logger.warning("Could not count the front page numbers", exc_info=True)
            return {}

    return cache.get_or_set("landing_stats", compute, 3600)


@require_http_methods(["GET"])
def index(request):
    if request.content_type == "application/json":
        return JsonResponse({"status": "ok"})
    if request.user.is_authenticated:
        return redirect("dashboard")
    return render(request, "landing.html", {"title": "Watchman", "stats": landing_stats()})


MATCH_FILTERS = {
    "open": Q(is_fp=False, is_ignored=False),
    "dismissed": Q(is_fp=True) | Q(is_ignored=True),
    "all": Q(),
}


@login_required
@require_http_methods(["GET"])
def dashboard(request):
    member = onboarding.membership_for(request.user) or onboarding.provision_user(
        request.user
    )
    context = {"title": "Dashboard", "member": member}

    if member is None:
        if request.user.is_staff:
            context["pending_clients"] = Client.objects.filter(
                is_active=False, approved_at__isnull=True
            ).order_by("created")
            context["pending_members"] = onboarding.pending_members().count()
            return render(request, "dashboard_staff.html", context)
        context["state"] = "no_client"
        try:
            business_domain(request.user.email)
        except DomainBlockedError:
            context["state"] = "domain_blocked"
        except EmailDomainError:
            pass
        return render(request, "dashboard_waiting.html", context)

    client = member.client
    context["client"] = client
    if member.is_declined:
        context["state"] = "member_declined"
    elif not member.is_approved:
        context["state"] = "member_pending"
    elif client.is_pending:
        context["state"] = "client_pending"
    elif not client.is_active:
        context["state"] = "client_inactive"
    if "state" in context:
        return render(request, "dashboard_waiting.html", context)

    show = request.GET.get("show")
    if show not in MATCH_FILTERS:
        show = "open"
    matches = Match.objects.filter(client=client)
    page = Paginator(
        matches.filter(MATCH_FILTERS[show])
        .select_related("search")
        .order_by("-created", "domain"),
        50,
    ).get_page(request.GET.get("page"))
    context.update(
        {
            "show": show,
            "page": page,
            "open_count": matches.filter(MATCH_FILTERS["open"]).count(),
            "dismissed_count": matches.filter(MATCH_FILTERS["dismissed"]).count(),
            "searches": Search.objects.filter(client=client, is_active=True),
            "awaiting_first_run": Search.objects.filter(
                client=client, is_active=True, backfilled_at__isnull=True
            ).exists(),
            "owned_domains": OwnedDomain.objects.filter(client=client).order_by("domain"),
            "pending_members": onboarding.pending_members(client).count()
            if member.is_admin
            else 0,
        }
    )
    return render(request, "dashboard.html", context)


def _under(domain):
    # Matches at `domain` or any name below it
    return Q(domain__iexact=domain) | Q(domain__iendswith=f".{domain}")


@member_required
@require_POST
def match_action(request, member, match_id):
    match = get_object_or_404(Match, id=match_id, client=member.client)
    action = request.POST.get("action")
    if action == "fp":
        match.is_fp = True
        match.is_reviewed = True
        match.is_new = False
        match.save()
        messages.success(request, f"{match.domain} marked as a false positive.")
    elif action == "reviewed":
        match.is_reviewed = True
        match.is_new = False
        match.save()
    elif action == "reopen":
        match.is_fp = False
        match.is_ignored = False
        match.is_reviewed = False
        match.save()
        messages.success(request, f"{match.domain} is back on the open list.")
    elif action == "ours":
        # Hides every name under the domain from the whole team, now and in
        # later runs, so it's the admin's call, as the Slack webhook is
        domain = registrable_domain(match.domain.lstrip("*."))
        if not member.is_admin:
            messages.error(request, "Only your team's admin can add to your domains.")
        elif not domain:
            messages.error(request, f"{match.domain} isn't a registrable domain.")
        else:
            OwnedDomain.objects.get_or_create(
                client=member.client, domain=domain, defaults={"added_by": request.user}
            )
            dismissed = Match.objects.filter(_under(domain), client=member.client).update(
                is_ignored=True, is_reviewed=True, is_new=False
            )
            messages.success(
                request,
                f"{domain} added to your domains. {dismissed} "
                f"match{'es' if dismissed != 1 else ''} under it dismissed, and "
                "names under it won't be reported again.",
            )
    else:
        messages.error(request, "Unknown action.")
    # Back to the tab and page the button was on, if that's on this site
    back = request.POST.get("return")
    if back and url_has_allowed_host_and_scheme(
        back, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(back)
    return redirect("dashboard")


@member_required
@require_POST
def owned_domain_remove(request, member, owned_id):
    owned = get_object_or_404(OwnedDomain, id=owned_id, client=member.client)
    if not member.is_admin:
        messages.error(request, "Only your team's admin can remove a domain.")
        return redirect("dashboard")
    # Reopen what this domain dismissed, but not matches still under another
    # of the client's domains (a parent or a subdomain of this one)
    reopen = Match.objects.filter(
        _under(owned.domain), client=member.client, is_fp=False, is_ignored=True
    )
    others = OwnedDomain.objects.filter(client=member.client).exclude(pk=owned.pk)
    for other in others.values_list("domain", flat=True):
        reopen = reopen.exclude(_under(other))
    reopen.update(is_ignored=False)
    owned.delete()
    messages.success(
        request, f"{owned.domain} removed from your domains. Its matches are open again."
    )
    return redirect("dashboard")


@member_required
@require_http_methods(["GET"])
def team(request, member):
    members = ClientUser.objects.filter(client=member.client).select_related("user")
    context = {
        "title": "Team",
        "member": member,
        "client": member.client,
        "members": members.filter(is_approved=True).order_by("user__email"),
        "requests": onboarding.pending_members(member.client)
        .select_related("user")
        .order_by("created"),
        "declined": members.filter(is_approved=False, declined_at__isnull=False).order_by(
            "user__email"
        ),
        "seats_left": onboarding.seats_left(member.client),
    }
    return render(request, "team.html", context)


@member_required
@require_POST
def team_action(request, member, member_id):
    if not member.is_admin:
        messages.error(request, "Only your team's admin can do that.")
        return redirect("team")
    other = get_object_or_404(ClientUser, id=member_id, client=member.client)
    action = request.POST.get("action")
    if action == "approve":
        try:
            onboarding.approve_member(other, approved_by=request.user)
        except onboarding.SeatLimitError as exc:
            messages.error(request, f"{exc} Remove someone first.")
        else:
            messages.success(request, f"{other.user.email} now has access.")
    elif action == "remove":
        if other.pk == member.pk:
            messages.error(request, "You can't remove yourself.")
        else:
            was_member = other.is_approved
            onboarding.decline_member(other)
            messages.success(
                request,
                f"{other.user.email} {'removed' if was_member else 'declined'}. "
                "You can still approve them later from this page.",
            )
    else:
        messages.error(request, "Unknown action.")
    return redirect("team")


class AlertForm(forms.Form):
    email_alerts = forms.BooleanField(
        required=False, label="Email me when new lookalikes are found"
    )
    slack_webhook = forms.URLField(
        required=False,
        label="Slack incoming webhook URL",
        help_text="Each new match is also posted to this Slack channel. Leave empty to turn Slack off.",
        assume_scheme="https",
    )

    def clean_slack_webhook(self):
        url = self.cleaned_data["slack_webhook"].strip()
        # Only Slack's own webhook host, so this can't be pointed at
        # arbitrary addresses for the server to call
        if url and not url.startswith(SLACK_WEBHOOK_PREFIX):
            raise forms.ValidationError(
                f"A Slack webhook URL starts with {SLACK_WEBHOOK_PREFIX}"
            )
        return url


@member_required
@require_http_methods(["GET", "POST"])
def alerts(request, member):
    client = member.client
    slack = AlertConfig.objects.filter(client=client, alert_type="slackWebhook").first()
    if request.method == "POST":
        form = AlertForm(request.POST)
        if not member.is_admin:
            # Where the team's alerts go is the admin's call
            form.fields.pop("slack_webhook")
        if form.is_valid():
            member.email_alerts = form.cleaned_data["email_alerts"]
            member.save(update_fields=["email_alerts"])
            if member.is_admin:
                url = form.cleaned_data["slack_webhook"]
                if url and slack:
                    slack.settings = {**(slack.settings or {}), "webhook": url}
                    slack.enabled = True
                    slack.save()
                elif url:
                    AlertConfig.objects.create(
                        client=client, alert_type="slackWebhook", settings={"webhook": url}
                    )
                elif slack:
                    slack.delete()
            messages.success(request, "Alert settings saved.")
            return redirect("alerts")
    else:
        form = AlertForm(
            initial={
                "email_alerts": member.email_alerts,
                "slack_webhook": (slack.settings or {}).get("webhook", "") if slack else "",
            }
        )
        if not member.is_admin:
            form.fields.pop("slack_webhook")
    context = {
        "title": "Alerts",
        "member": member,
        "client": client,
        "form": form,
        "digest_on": AlertConfig.objects.filter(
            client=client, alert_type="emailDigest", enabled=True
        ).exists(),
    }
    return render(request, "alerts.html", context)
