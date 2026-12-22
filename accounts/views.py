import ipaddress
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.core.mail import send_mail
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods, require_POST

from .email_domains import EmailDomainError, business_domain
from .forms import CodeForm, EmailForm
from .models import LoginCode, LoginCodeError

logger = logging.getLogger(__name__)

SESSION_EMAIL = "login_email"
SESSION_NEXT = "login_next"
# The id of the code this sign-in asked for; only that code is checked
SESSION_CODE = "login_code_id"


def _safe_next(request, candidate):
    if candidate and url_has_allowed_host_and_scheme(
        candidate, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return candidate
    return settings.LOGIN_REDIRECT_URL


# Stands in for the client's address when the request carries none. A code
# with no address at all is one issued on the host, which skips the limits
# and works in any session, so a web request must never be recorded that way.
UNKNOWN_IP = "0.0.0.0"


def _ip_address(value):
    """`value` as an IP address, or None if it isn't one. Takes the forms a
    proxy may send: 203.0.113.5:4711, [2001:db8::1]:4711."""
    value = (value or "").strip()
    if value.startswith("["):
        value = value[1:].split("]", 1)[0]
    elif value.count(":") == 1:
        value = value.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


# The warning about requests with no address is logged once per process: on
# a host in that state every sign-in request would repeat it.
_warned_no_address = False


def _client_ip(request):
    """The address the limits on codes are counted against. Always an IP
    address, never empty. Worked out once per request."""
    ip = getattr(request, "_login_client_ip", None)
    if ip is None:
        ip = request._login_client_ip = _find_client_ip(request)
    return ip


def _find_client_ip(request):
    global _warned_no_address
    # X-Forwarded-For is only believed behind a proxy (USE_X_FORWARDED_PROTO).
    # Each proxy appends the address it was called from, so with one proxy
    # the client is the last entry, and with a CDN in front of a load
    # balancer (TRUSTED_PROXY_COUNT=2) the one before it. Anything further
    # left was sent by the client. A header shorter than that came by a
    # shorter route; its first entry is the best there is.
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded and getattr(settings, "SECURE_PROXY_SSL_HEADER", None):
        entries = forwarded.split(",")
        hops = max(getattr(settings, "TRUSTED_PROXY_COUNT", 1), 1)
        ip = _ip_address(entries[-min(hops, len(entries))])
        if ip:
            return ip
    ip = _ip_address(request.META.get("REMOTE_ADDR"))
    if ip:
        return ip
    # gunicorn on a unix socket gives no address. Every such request then
    # shares one allowance, which is strict but safe.
    if not _warned_no_address:
        _warned_no_address = True
        logger.warning(
            "Sign-in requests are arriving with no client address and are all "
            "counted as %s, so they share one allowance of login codes. Behind "
            "a proxy, set USE_X_FORWARDED_PROTO and have the proxy send "
            "X-Forwarded-For.",
            UNKNOWN_IP,
        )
    return UNKNOWN_IP


def send_login_code(request, email, replaces=None):
    """Issue a code for `email` and send it, unless the address may not sign in.

    Returns the LoginCode, whose id the caller keeps in the session.

    An address that can't sign in (deactivated, or unknown while registration
    is closed) gets no email, but its request is recorded and rate-limited
    like any other, so the page answers the same way and can't be used to
    discover which addresses have accounts.
    """
    User = get_user_model()
    user = User.objects.filter(email__iexact=email).first()
    deliverable = True
    if user is not None and not user.is_active:
        logger.info("Login code requested for deactivated account %s", email)
        deliverable = False
    if user is None and not settings.OPEN_REGISTRATION:
        logger.info("Login code requested for unknown address %s; registration is closed", email)
        deliverable = False

    login_code, code = LoginCode.issue(
        email, ip=_client_ip(request), deliverable=deliverable, replaces=replaces
    )
    if not deliverable:
        return login_code
    context = {
        "code": code,
        "ttl": settings.LOGIN_CODE_TTL_MINUTES,
        "base_url": settings.BASE_URL,
    }
    try:
        send_mail(
            subject=f"Your Watchman login code is {code}",
            message=render_to_string("accounts/login_code.txt", context),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[email],
        )
    except Exception:
        # Still go on to the code form: an operator can hand out a code
        # with `manage.py login_code` while mail is down
        logger.error("Could not email login code %s to %s", login_code.pk, email, exc_info=True)
        messages.error(
            request,
            "We couldn't send the email just now. If an administrator gave you a "
            "code, enter it below; otherwise try again in a few minutes.",
        )
        login_code.email_failed = True
        return login_code
    logger.info("Sent login code %s to %s", login_code.pk, email)
    return login_code


def check_can_register(email):
    """Turn away a new address that isn't a business address.

    Raises EmailDomainError. Existing accounts are not checked, so an admin
    can still create a user at any address. That does mean an address at a
    free provider answers differently when it has an account; only
    admin-created users can be in that position.
    """
    if not settings.OPEN_REGISTRATION:
        return
    if get_user_model().objects.filter(email__iexact=email).exists():
        return
    business_domain(email, check_mx=True)


def provision(user):
    # Attach the user to the client for their email domain, creating it
    # (pending approval) if they are the first from that domain. A failure
    # here must not stop the sign-in; the dashboard tries again.
    from Watchman.onboarding import provision_user

    try:
        provision_user(user)
    except Exception:
        logger.error("Could not set up a client for %s", user.email, exc_info=True)


@require_http_methods(["GET", "POST"])
def login(request):
    """Step 1: ask for an email address and send it a code.

    This is also registration: an address with no account gets one when its
    first code is verified.
    """
    next_url = request.POST.get("next") or request.GET.get("next") or ""
    # Someone already signed in only lands here with a `next` when that page
    # turned them away (the admin, say). Sending them back to it would loop,
    # so they get the form to sign in with another address instead.
    signed_in_as = request.user.email if request.user.is_authenticated else None
    if signed_in_as and request.method == "GET" and not next_url:
        return redirect(settings.LOGIN_REDIRECT_URL)

    if request.method == "POST":
        form = EmailForm(request.POST)
        if form.is_valid():
            email = form.cleaned_data["email"]
            replaces = None
            if request.session.get(SESSION_EMAIL) == email:
                replaces = request.session.get(SESSION_CODE)
            ip = _client_ip(request)
            try:
                # Limits first: the registration check can wait seconds on DNS
                LoginCode.check_limits(email, ip)
                try:
                    check_can_register(email)
                except EmailDomainError:
                    LoginCode.record_refused(email, ip)
                    raise
                login_code = send_login_code(request, email, replaces=replaces)
            except (EmailDomainError, LoginCodeError) as exc:
                form.add_error("email", str(exc))
            else:
                request.session[SESSION_EMAIL] = email
                request.session[SESSION_NEXT] = next_url
                request.session[SESSION_CODE] = login_code.pk
                return redirect("accounts:verify")
    else:
        form = EmailForm(initial={"email": request.session.get(SESSION_EMAIL, "")})

    return render(
        request,
        "accounts/login.html",
        {"form": form, "next": next_url, "signed_in_as": signed_in_as},
    )


@require_http_methods(["GET", "POST"])
def verify(request):
    """Step 2: check the code. On success, sign in, creating the account if new."""
    email = request.session.get(SESSION_EMAIL)
    code_id = request.session.get(SESSION_CODE)
    if not email or not code_id:
        return redirect("accounts:login")

    if request.method == "POST":
        form = CodeForm(request.POST)
        if form.is_valid():
            try:
                LoginCode.verify(email, form.cleaned_data["code"], code_id=code_id)
            except LoginCodeError as exc:
                form.add_error("code", str(exc))
            else:
                User = get_user_model()
                user, created = User.objects.get_or_create(
                    email=email, defaults={"user_type": "client"}
                )
                if created:
                    user.set_unusable_password()
                    user.save(update_fields=["password"])
                    logger.info("Registered new user %s", email)
                if not user.is_active:
                    form.add_error(None, "This account has been deactivated.")
                else:
                    # Read these first: signing in as a different user than
                    # the one signed in now starts a new, empty session
                    next_url = request.session.pop(SESSION_NEXT, "")
                    request.session.pop(SESSION_EMAIL, None)
                    request.session.pop(SESSION_CODE, None)
                    auth_login(request, user)
                    provision(user)
                    return redirect(_safe_next(request, next_url))
    else:
        form = CodeForm()

    return render(
        request,
        "accounts/verify.html",
        {
            "form": form,
            "email": email,
            "ttl": settings.LOGIN_CODE_TTL_MINUTES,
            "code_length": LoginCode.CODE_LENGTH,
        },
    )


@require_POST
def resend(request):
    """Send a fresh code to the address from step 1."""
    email = request.session.get(SESSION_EMAIL)
    if not email:
        return redirect("accounts:login")
    try:
        login_code = send_login_code(
            request, email, replaces=request.session.get(SESSION_CODE)
        )
    except LoginCodeError as exc:
        messages.error(request, str(exc))
    else:
        request.session[SESSION_CODE] = login_code.pk
        if not getattr(login_code, "email_failed", False):
            messages.success(request, f"A new code is on its way to {email}.")
    return redirect("accounts:verify")


@require_http_methods(["GET", "POST"])
def logout(request):
    # Only a POST signs out. A GET (an old link, or another site's <img>)
    # gets a button, so no other page can sign anyone out.
    if request.method == "POST":
        auth_logout(request)
        return redirect(reverse("accounts:login"))
    if not request.user.is_authenticated:
        return redirect(reverse("accounts:login"))
    return render(request, "accounts/logout.html")
