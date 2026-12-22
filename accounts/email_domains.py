"""Decide whether an email address is a business address, and which domain it
belongs to.

Registration is for people who want to monitor their employer's domain, so an
address at a free mailbox provider (gmail.com and the like) is turned away:
anyone can get one, and it names no business. The provider list is
accounts/data/free_email_domains.txt; EmailDomainRule rows in the admin block
more domains or let a listed one through.
"""

import logging
import time
from functools import lru_cache
from pathlib import Path

import dns.exception
import dns.resolver
import tldextract
from django.conf import settings

logger = logging.getLogger(__name__)

FREE_DOMAINS_FILE = Path(__file__).parent / "data" / "free_email_domains.txt"

# The bundled copy of the public suffix list. Nothing is fetched at run time.
# Its private section (azurewebsites.net, github.io...) counts, so a name on a
# hosting platform reduces to that customer's name, not the whole platform.
_extract = tldextract.TLDExtract(
    suffix_list_urls=(), cache_dir=None, include_psl_private_domains=True
)


class EmailDomainError(Exception):
    """The address can't be used to register. The message is safe to show the user."""


class DomainBlockedError(EmailDomainError):
    """An admin has blocked the domain (an Email domain rule), and it isn't a
    mailbox provider: a company whose sign-up was turned down, say."""


def registrable_domain(host):
    """The domain someone registered: mail.corp.example.co.uk -> example.co.uk.

    Returns "" for a host that isn't under a public suffix.
    """
    host = (host or "").strip().strip(".").lower()
    return _extract(host).top_domain_under_public_suffix


@lru_cache(maxsize=1)
def free_email_domains():
    domains = set()
    for line in FREE_DOMAINS_FILE.read_text().splitlines():
        line = line.split("#", 1)[0].strip().lower()
        if line:
            domains.add(line)
    return frozenset(domains)


def _candidates(host):
    # host and each parent down to the registrable domain: a.b.example.com,
    # b.example.com, example.com
    registrable = registrable_domain(host)
    names = []
    while host:
        names.append(host)
        if host == registrable or "." not in host:
            break
        host = host.split(".", 1)[1]
    return names


FREE_PROVIDER = "free"
BLOCKED = "blocked"


def registration_block(host):
    """Why addresses at `host` can't register: FREE_PROVIDER for a free
    mailbox provider, BLOCKED for a domain an admin's rule blocks that isn't
    one, None if they can."""
    from .models import EmailDomainRule

    names = _candidates((host or "").strip().lower())
    listed = any(name in free_email_domains() for name in names)
    rules = dict(
        EmailDomainRule.objects.filter(domain__in=names).values_list("domain", "action")
    )
    # The most specific rule wins, and any rule beats the file
    for name in names:
        if name in rules:
            if rules[name] != EmailDomainRule.BLOCK:
                return None
            return FREE_PROVIDER if listed else BLOCKED
    return FREE_PROVIDER if listed else None


def is_free_email_domain(host):
    """True when addresses at `host` (or a parent of it) can't register: a
    free mailbox provider, or a domain blocked by a rule."""
    return registration_block(host) is not None


def accepts_mail(domain):
    """True unless DNS says outright that `domain` can't receive mail: the
    name doesn't exist, it publishes a null MX ("0 ."), or it has neither an
    MX record nor an address. A domain without an MX record takes mail at its
    address record.

    A lookup that times out or fails counts as accepting, so a DNS problem on
    our side doesn't turn people away.
    """
    # Each lookup gets what is left of five seconds between them
    deadline = time.monotonic() + 5
    for record in ("MX", "A", "AAAA"):
        try:
            answer = dns.resolver.resolve(
                domain, record, lifetime=max(deadline - time.monotonic(), 0.5)
            )
        except dns.resolver.NXDOMAIN:
            return False
        except dns.resolver.NoAnswer:
            continue
        except dns.exception.DNSException:
            logger.warning(
                "%s lookup for %s failed; letting it through", record, domain, exc_info=True
            )
            return True
        if record == "MX":
            # A null MX says the domain takes no mail at all
            return any(str(getattr(mx, "exchange", "")) != "." for mx in answer)
        return True
    return False


def business_domain(email, check_mx=False):
    """The registrable domain of a business email address.

    Raises EmailDomainError for a free or disposable provider, a domain that
    isn't registrable, or (with check_mx) one that can't receive mail.
    """
    host = (email or "").rsplit("@", 1)[-1].strip().lower()
    domain = registrable_domain(host)
    if not domain:
        raise EmailDomainError("That doesn't look like a company email address.")
    block = registration_block(host)
    if block == BLOCKED:
        raise DomainBlockedError(f"Sign-ups from {host} aren't being accepted.")
    if block:
        raise EmailDomainError(
            f"{host} is a personal email provider. Watchman monitors the domain "
            "of your work email, so please sign up with your work address."
        )
    if check_mx and settings.SIGNUP_CHECK_MX and not accepts_mail(host):
        raise EmailDomainError(
            f"{host} doesn't accept email. Please check the address for typos."
        )
    return domain
