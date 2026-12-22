import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.db import models
from django.db.models import Count, F, Q, Sum
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac


def normalize_email(email):
    """Lower-case and trim an address so lookups and uniqueness are case-insensitive."""
    return (email or "").strip().lower()


class CustomUserManager(BaseUserManager):
    """Users are identified by email. There are no usernames and no usable passwords."""

    use_in_migrations = True

    def _create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError("An email address is required")
        user = self.model(email=normalize_email(email), **extra_fields)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save(using=self._db)
        return user

    def create_user(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)
        return self._create_user(email, password, **extra_fields)

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("user_type", "admin")
        if not extra_fields["is_staff"] or not extra_fields["is_superuser"]:
            raise ValueError("A superuser must have is_staff=True and is_superuser=True")
        return self._create_user(email, password, **extra_fields)

    def get_by_natural_key(self, email):
        return self.get(**{f"{self.model.USERNAME_FIELD}__iexact": normalize_email(email)})


class CustomUser(AbstractUser):
    USER_TYPE_CHOICES = (
        ("client", "client"),
        ("clientAdmin", "clientAdmin"),
        ("admin", "admin"),
    )

    # No usernames: the email address identifies the account. Login is by
    # one-time code sent to that address (see LoginCode), so the inherited
    # password field is only ever set to an unusable value.
    username = None
    email = models.EmailField("email address", unique=True)
    user_type = models.CharField(
        max_length=20, choices=USER_TYPE_CHOICES, default="client"
    )

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    objects = CustomUserManager()

    def is_admin(self):
        return self.user_type == "admin"

    def __str__(self):
        return self.email


class LoginCodeError(Exception):
    """A code could not be issued or verified. The message is safe to show the user."""


class LoginCode(models.Model):
    """A one-time numeric code emailed to an address to sign in.

    Only an HMAC of the code is stored. A code is valid once, until it
    expires, and only for a limited number of guesses.
    """

    CODE_LENGTH = 6
    # A code issued on the host (no IP address) is this long instead. It is
    # the way back in when an address has been locked out by wrong guesses,
    # so it is checked ahead of the guess limits, and has to be too long to
    # guess without them.
    HOST_CODE_LENGTH = 12

    email = models.EmailField(db_index=True)
    code_hash = models.CharField(max_length=64)
    created = models.DateTimeField(default=timezone.now, db_index=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    requested_ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ["-created"]

    def __str__(self):
        return f"{self.email} ({self.created:%Y-%m-%d %H:%M})"

    # --- helpers -----------------------------------------------------------

    @staticmethod
    def hash_code(email, code):
        return salted_hmac(
            "accounts.LoginCode", f"{normalize_email(email)}:{code}", algorithm="sha256"
        ).hexdigest()

    @classmethod
    def generate_code(cls, length=None):
        length = length or cls.CODE_LENGTH
        return f"{secrets.randbelow(10 ** length):0{length}d}"

    @property
    def is_expired(self):
        return self.expires_at <= timezone.now()

    @property
    def is_usable(self):
        return (
            self.used_at is None
            and not self.is_expired
            and self.attempts < settings.LOGIN_CODE_MAX_ATTEMPTS
        )

    def invalidate(self):
        self.expires_at = timezone.now()
        self.save(update_fields=["expires_at"])

    # --- issue / verify ------------------------------------------------------

    @classmethod
    def issue(cls, email, ip=None, deliverable=True, replaces=None):
        """Create a fresh code for `email`.

        Returns (login_code, plain_code). Raises LoginCodeError when this
        address has been asked for too quickly or too often from this
        network, too often from all networks together, or the network has
        asked for too many codes overall.

        Without `ip` the code is being issued on the host by an operator: it
        is HOST_CODE_LENGTH digits long, works in any session, and is not
        held back by the limit across networks or by wrong guesses (see
        verify), so it still works for an address someone has locked out.

        A code belongs to the sign-in that asked for it: the views keep its id
        in the session and verify only against that code. A new request
        retires only the code it `replaces` (that session's previous one), so
        someone else asking for codes for an address can't cancel the code its
        owner is about to type.

        With deliverable=False the row is recorded but no code can ever match
        it, and plain_code is None. The views use that for addresses that may
        not sign in, so those hit the same rate limits and give the same
        answers as addresses that can.
        """
        email = normalize_email(email)
        now = timezone.now()
        cls.check_limits(email, ip, now)
        cls.prune(now)

        code = None
        if deliverable:
            code = cls.generate_code(cls.CODE_LENGTH if ip else cls.HOST_CODE_LENGTH)
        login_code = cls.objects.create(
            email=email,
            # An undeliverable row hashes a long random token, which no
            # six-digit guess can equal
            code_hash=cls.hash_code(email, code or secrets.token_hex(32)),
            created=now,
            expires_at=now + timedelta(minutes=settings.LOGIN_CODE_TTL_MINUTES),
            requested_ip=ip,
        )
        # Requests that arrive together all pass the check above, each before
        # the others' rows exist. Checked again now that this one's row is
        # saved, they see each other, so the limits hold.
        try:
            cls.check_limits(email, ip, now, claimed=login_code)
        except LoginCodeError:
            login_code.delete()
            raise
        if replaces:
            cls.objects.filter(
                pk=replaces, email=email, used_at__isnull=True, expires_at__gt=now
            ).update(expires_at=now)
        return login_code, code

    @classmethod
    def record_refused(cls, email, ip=None):
        """Note a request that was turned away before any code was made (an
        address that may not register). It counts towards the hourly limits,
        so the checks behind the refusal can't be run without limit."""
        now = timezone.now()
        return cls.objects.create(
            email=normalize_email(email),
            code_hash=cls.hash_code(email, secrets.token_hex(32)),
            created=now,
            expires_at=now,
            requested_ip=ip,
        )

    @classmethod
    def check_limits(cls, email, ip=None, now=None, claimed=None):
        """Raise LoginCodeError if a code for `email` may not be requested
        from `ip` now.

        issue() calls this before making a code, and again with the new row
        as `claimed`: the row itself isn't counted then, and only rows made
        before it hold it to the resend wait, so of two requests arriving
        together the first still gets its code.
        """
        email = normalize_email(email)
        now = now or timezone.now()
        hour_ago = now - timedelta(hours=1)
        rows = cls.objects.filter(created__gt=hour_ago)
        if claimed is not None:
            rows = rows.exclude(pk=claimed.pk)

        # Counted per network, so requests from elsewhere can't use up the
        # owner's allowance. Guessing is capped per address in verify().
        recent = rows.filter(email=email, requested_ip=ip)
        if recent.count() >= settings.LOGIN_CODE_MAX_PER_HOUR:
            raise LoginCodeError(
                "Too many codes have been requested for that address. "
                "Please try again in an hour."
            )
        if ip:
            # From every network together, so a pool of addresses can't be
            # used to flood one mailbox. Higher than the per-network limit,
            # so it takes several networks to use up.
            everywhere = rows.filter(email=email).count()
            if everywhere >= settings.LOGIN_CODE_MAX_PER_HOUR_PER_ADDRESS:
                raise LoginCodeError(
                    "Too many codes have been requested for that address. "
                    "Please try again in an hour."
                )
            # And in a day, so the hourly allowance can't be used up hour
            # after hour. Rows are kept for longer than that (KEEP_FOR).
            today = cls.objects.filter(email=email, created__gt=now - timedelta(days=1))
            if claimed is not None:
                today = today.exclude(pk=claimed.pk)
            if today.count() >= settings.LOGIN_CODE_MAX_PER_DAY_PER_ADDRESS:
                raise LoginCodeError(
                    "Too many codes have been requested for that address. "
                    "Please try again tomorrow."
                )
            from_ip = rows.filter(requested_ip=ip).count()
            if from_ip >= settings.LOGIN_CODE_MAX_PER_HOUR_PER_IP:
                raise LoginCodeError(
                    "Too many codes have been requested from your network. "
                    "Please try again in an hour."
                )
        if claimed is not None:
            recent = recent.filter(pk__lt=claimed.pk)
        # Refused requests (expired the moment they were made) count above,
        # but aren't a code that was "just sent"
        latest = recent.filter(expires_at__gt=F("created")).first()
        if latest:
            wait = settings.LOGIN_CODE_RESEND_SECONDS - (now - latest.created).total_seconds()
            if wait > 0:
                raise LoginCodeError(
                    f"A code was just sent. Please wait {int(wait) + 1} seconds "
                    "before requesting another."
                )

    # Rows are deleted this long after they were made. The longest look back
    # is a day: the daily limits on codes and on wrong guesses.
    KEEP_FOR = timedelta(days=2)

    @classmethod
    def prune(cls, now=None):
        now = now or timezone.now()
        return cls.objects.filter(created__lt=now - cls.KEEP_FOR).delete()[0]

    @classmethod
    def recent_failures(cls, email, now=None, window=timedelta(hours=1)):
        """Wrong guesses at `email`'s codes within `window`, from anywhere."""
        now = now or timezone.now()
        totals = cls.objects.filter(
            email=normalize_email(email), created__gt=now - window
        ).aggregate(
            guesses=Sum("attempts"),
            used=Count("pk", filter=Q(used_at__isnull=False, attempts__gt=0)),
        )
        # A used code's last guess was the right one. (A host-issued code is
        # used without a guess being counted.)
        return (totals["guesses"] or 0) - totals["used"]

    @classmethod
    def verify(cls, email, code, code_id=None):
        """Consume the code `code_id` for `email` if `code` matches it.

        Without code_id the newest live code for the address is used. A code
        issued on the host (requested_ip empty, as the login_code command
        does) is accepted in any session and is checked first, ahead of the
        limits on wrong guesses: an operator hands one out when email is down
        or when wrong guesses have locked the address out. It is long enough
        (HOST_CODE_LENGTH) that guessing at it needs no limit.

        Returns True on success. Raises LoginCodeError with a message for
        the user otherwise. Every wrong guess counts against the code, and
        against an hourly limit for the address that holds however many
        networks the guesses come from.
        """
        email = normalize_email(email)
        now = timezone.now()
        live = cls.objects.filter(email=email, used_at__isnull=True, expires_at__gt=now)
        guess = cls.hash_code(email, code)

        from_host = None
        for candidate in live.filter(requested_ip__isnull=True):
            if constant_time_compare(candidate.code_hash, guess):
                from_host = candidate
        if from_host is not None:
            # Only one request can mark the code used, so it signs in once
            used = cls.objects.filter(pk=from_host.pk, used_at__isnull=True).update(used_at=now)
            if not used:
                raise LoginCodeError("That code has expired. Please request a new one.")
            if code_id is not None and code_id != from_host.pk:
                # This session's own code is done too
                live.filter(pk=code_id).update(expires_at=now)
            return True

        if code_id is not None:
            login_code = live.filter(pk=code_id).first()
        else:
            login_code = live.order_by("-created").first()
        if login_code is None:
            raise LoginCodeError("That code has expired. Please request a new one.")

        if cls.recent_failures(email, now) >= settings.LOGIN_CODE_MAX_FAILURES_PER_HOUR:
            raise LoginCodeError(
                "Too many incorrect codes have been entered for this address. "
                "Please try again in an hour."
            )
        if (
            cls.recent_failures(email, now, window=timedelta(days=1))
            >= settings.LOGIN_CODE_MAX_FAILURES_PER_DAY
        ):
            raise LoginCodeError(
                "Too many incorrect codes have been entered for this address. "
                "Please try again tomorrow."
            )

        # Claim the attempt in the database before looking at the guess, so
        # guesses sent in parallel can't all be checked against one count.
        claimed = cls.objects.filter(
            pk=login_code.pk,
            used_at__isnull=True,
            attempts__lt=settings.LOGIN_CODE_MAX_ATTEMPTS,
        ).update(attempts=F("attempts") + 1)
        if not claimed:
            login_code.invalidate()
            raise LoginCodeError("Too many incorrect attempts. Please request a new code.")
        login_code.refresh_from_db(fields=["attempts"])

        if not constant_time_compare(login_code.code_hash, guess):
            remaining = settings.LOGIN_CODE_MAX_ATTEMPTS - login_code.attempts
            if remaining <= 0:
                login_code.invalidate()
                raise LoginCodeError(
                    "Too many incorrect attempts. Please request a new code."
                )
            raise LoginCodeError(
                f"That code is not correct. {remaining} "
                f"attempt{'s' if remaining != 1 else ''} left."
            )

        # Only one request can mark the code used, so it signs in once
        used = cls.objects.filter(pk=login_code.pk, used_at__isnull=True).update(used_at=now)
        if not used:
            raise LoginCodeError("That code has expired. Please request a new one.")
        return True

class EmailDomainRule(models.Model):
    """An override of the free-email-provider list (accounts/data/free_email_domains.txt).

    "block" stops addresses at a domain from registering; "allow" lets a
    domain on the list through. A rule covers the domain's subdomains.
    """

    BLOCK = "block"
    ALLOW = "allow"
    ACTION_CHOICES = ((BLOCK, "Block registration"), (ALLOW, "Allow registration"))

    domain = models.CharField(max_length=255, unique=True)
    action = models.CharField(max_length=8, choices=ACTION_CHOICES, default=BLOCK)
    note = models.CharField(max_length=255, blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["domain"]

    def save(self, *args, **kwargs):
        self.domain = (self.domain or "").strip().strip(".").lower()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.action} {self.domain}"
