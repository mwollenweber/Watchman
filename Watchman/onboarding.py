"""Self-registration: turn a signed-in user into a member of a client, and
the approval steps in between.

    first person at example.com signs in
        -> Client "example.com" is created, pending, with them as its admin
        -> the site's admins are emailed
        -> an admin approves it (Django admin): the brand search and the
           email digest are created and the user is told
    a coworker signs in later
        -> a membership is created, unapproved
        -> the client's admins are emailed and approve it on the Team page

With SIGNUP_REQUIRES_APPROVAL off the first step approves itself. Coworkers
always need their client admin's approval.
"""

import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.utils import timezone

from accounts.email_domains import EmailDomainError, business_domain
from accounts.models import EmailDomainRule
from Watchman.brand import brand_label
from Watchman.models import AlertConfig, Client, ClientUser, Search, drop_client_admin

logger = logging.getLogger(__name__)


class SeatLimitError(Exception):
    """The client already has as many users as it is allowed."""


def membership_for(user):
    """The user's ClientUser, or None if they belong to no client."""
    if not user.is_authenticated:
        return None
    return ClientUser.objects.filter(user=user).select_related("client", "user").first()


def provision_user(user):
    """Give `user` a membership based on their email domain, if they have none.

    Returns the ClientUser, or None for staff and for addresses that aren't
    business addresses (which can only exist if an admin created the user).
    """
    membership = membership_for(user)
    if membership or user.is_staff or user.is_superuser:
        return membership
    try:
        domain = business_domain(user.email)
    except EmailDomainError:
        logger.info(f"{user.email} is not a business address; no client created")
        return None

    client = Client.objects.filter(domain__iexact=domain).order_by("id").first()
    created = False
    if client is None:
        try:
            with transaction.atomic():
                client = Client.objects.create(
                    name=domain,
                    domain=domain,
                    is_verified=True,
                    max_seats=settings.SIGNUP_MAX_SEATS,
                )
            created = True
        except IntegrityError:
            # Someone else at the domain registered at the same moment...
            client = Client.objects.filter(domain__iexact=domain).order_by("id").first()
            if client is None:
                # ...or a client watching another domain is named after this one
                with transaction.atomic():
                    client = Client.objects.create(
                        name=_free_client_name(domain),
                        domain=domain,
                        is_verified=True,
                        max_seats=settings.SIGNUP_MAX_SEATS,
                    )
                created = True

    # Whoever creates a client runs it: they approve the coworkers who
    # follow. Whether the client itself is monitored is still up to the
    # site's admins. Someone arriving at a client that already exists always
    # waits for approval, even if it has no users yet (one set up by hand).
    membership, _ = ClientUser.objects.get_or_create(
        user=user, defaults={"client": client, "is_approved": created}
    )
    if created:
        user.user_type = "clientAdmin"
        user.save(update_fields=["user_type"])

    if created:
        logger.info(f"New client {client} registered by {user.email}")
        if settings.SIGNUP_REQUIRES_APPROVAL:
            notify_site_admins(client, user)
        else:
            approve_client(client)
    elif not membership.is_approved:
        logger.info(f"{user.email} asked to join {client}")
        notify_client_admins(membership)
    return membership


def _free_client_name(domain):
    # Client names are unique; "acme.com (2)" when "acme.com" is taken
    n = 2
    while Client.objects.filter(name=f"{domain} ({n})").exists():
        n += 1
    return f"{domain} ({n})"


def approve_client(client, approved_by=None, notify=True):
    """Start monitoring `client` and tell its users. Safe to call again.

    The first approval of a self-registered client (one a user has signed in
    for) also creates its brand search and email digest. A client set up by
    hand is only switched on; its searches and alerts are the admin's to add.
    """
    newly_approved = client.approved_at is None
    # As the database has it: the admin form has saved is_active by the time
    # it calls this, and restarts the searches itself
    if not Client.objects.filter(pk=client.pk, is_active=True).exists():
        restart_searches(client)
    client.is_active = True
    if newly_approved:
        client.approved_at = timezone.now()
        client.approved_by = approved_by
    client.save(update_fields=["is_active", "approved_at", "approved_by"])
    if not newly_approved or not client.is_verified:
        return client

    label = brand_label(client.domain)
    if label and not Search.objects.filter(client=client).exists():
        # backfilled_at is left empty, so the next run_searches reads every
        # name already collected for this client
        Search.objects.create(
            client=client, method="brand", criteria=label, database="all"
        )
    if not AlertConfig.objects.filter(client=client).exists():
        AlertConfig.objects.create(client=client, alert_type="emailDigest", settings={})

    if notify:
        recipients = list(
            ClientUser.objects.filter(
                client=client, is_approved=True, user__is_active=True
            ).values_list("user__email", flat=True)
        )
        _send(
            recipients,
            f"Watchman is now monitoring {client.domain or client.name}",
            "email/client_approved.txt",
            {"client": client},
        )
    return client


class NotPendingError(Exception):
    """Only a sign-up that is still waiting for approval can be turned down."""


def reject_client(client, rejected_by=None):
    """Turn down a sign-up that is waiting for approval.

    Deleting the client alone doesn't last: the user's next visit sets it up
    again and the site's admins are emailed again. So its domain is blocked
    from registering as well (an Email domain rule, which an admin can remove
    to let the domain back in). Its users keep their accounts and are told
    their address has no company here.
    """
    if not client.is_pending:
        raise NotPendingError(f"{client} isn't waiting for approval.")
    if client.domain:
        note = f"Sign-up turned down {timezone.now():%Y-%m-%d}"
        if rejected_by:
            note += f" by {rejected_by.email}"
        EmailDomainRule.objects.update_or_create(
            domain=client.domain.strip().strip(".").lower(),
            defaults={"action": EmailDomainRule.BLOCK, "note": note[:255]},
        )
    logger.info(f"Sign-up for {client} turned down")
    client.delete()


def restart_searches(client):
    """Make the client's searches read every collected name again.

    For a client that is being switched on. While it was off, new names were
    marked processed without its searches seeing them, and an incremental
    run never goes back to those.
    """
    return Search.objects.filter(client=client).update(backfilled_at=None)


def seats_left(client):
    """How many more users the client may have; None for no limit."""
    if client.max_seats <= 0:
        return None
    used = ClientUser.objects.filter(client=client, is_approved=True).count()
    return max(client.max_seats - used, 0)


def approve_member(membership, approved_by=None):
    """Let a coworker into their client. Raises SeatLimitError when it's full."""
    with transaction.atomic():
        # Lock the client so approvals running at once count seats one at a time
        client = Client.objects.select_for_update().get(pk=membership.client_id)
        membership.refresh_from_db(fields=["is_approved"])
        if membership.is_approved:
            return membership
        if seats_left(client) == 0:
            raise SeatLimitError(f"{client} already has its {client.max_seats} users.")
        membership.is_approved = True
        membership.approved_by = approved_by
        membership.declined_at = None
        membership.save(update_fields=["is_approved", "approved_by", "declined_at"])
    membership.client = client
    if not _client_admins(client).exists():
        # The first user of a client that was set up by hand runs it
        membership.user.user_type = "clientAdmin"
        membership.user.save(update_fields=["user_type"])
    if not client.is_verified:
        client.is_verified = True
        client.save(update_fields=["is_verified"])
    _send(
        [membership.user.email],
        f"You now have access to {membership.client.domain or membership.client.name} on Watchman",
        "email/member_approved.txt",
        {"client": membership.client},
    )
    return membership


def decline_member(membership):
    """Turn down a coworker's request, or remove a member.

    The membership is kept, marked declined: deleting it would have the
    user's next visit set it up again and email the admins again. They see
    that they were turned down, and an admin can still approve them later.
    Any admin rights they had go with it.
    """
    membership.is_approved = False
    membership.declined_at = timezone.now()
    membership.save(update_fields=["is_approved", "declined_at"])
    drop_client_admin(membership.user_id)
    return membership


def pending_members(client=None):
    """Requests to join that are still waiting for an answer."""
    waiting = ClientUser.objects.filter(is_approved=False, declined_at__isnull=True)
    return waiting.filter(client=client) if client is not None else waiting


def _client_admins(client):
    return ClientUser.objects.filter(
        client=client,
        is_approved=True,
        user__user_type="clientAdmin",
        user__is_active=True,
    )


def site_admin_emails():
    User = get_user_model()
    emails = set(
        User.objects.filter(is_superuser=True, is_active=True).values_list(
            "email", flat=True
        )
    )
    emails.update(settings.SIGNUP_NOTIFY_EMAILS)
    # Superusers the migration couldn't find an address for
    return sorted(e for e in emails if e and not e.endswith("@placeholder.invalid"))


def notify_site_admins(client, user):
    _send(
        site_admin_emails(),
        f"Watchman: {client.domain} is waiting for approval",
        "email/client_pending.txt",
        {"client": client, "user": user},
    )


def notify_client_admins(membership):
    client = membership.client
    recipients = list(_client_admins(client).values_list("user__email", flat=True))
    # A client set up by hand may have no admin of its own
    _send(
        recipients or site_admin_emails(),
        f"Watchman: {membership.user.email} asked to join {client.domain or client.name}",
        "email/member_pending.txt",
        {"client": client, "member": membership.user, "has_client_admin": bool(recipients)},
    )


def _send(recipients, subject, template, context):
    # Notices are best effort: a mail failure must not undo a sign-in or an
    # approval.
    context = {"base_url": settings.BASE_URL, **context}
    body = render_to_string(template, context)
    for recipient in recipients:
        try:
            send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [recipient])
        except Exception:
            logger.error(f"Could not email {recipient}: {subject}", exc_info=True)
