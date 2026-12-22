from datetime import timedelta
from django.forms.models import model_to_dict
from accounts.models import CustomUser
from django.utils import timezone
from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver


def one_year_ago():
    # Default for the "last run" timestamps, so new rows count as long overdue.
    # Must stay a callable: timezone.now() - timedelta(...) written inline is
    # evaluated once at import, which froze the date and made every
    # makemigrations run write a new migration. Migrations refer to this name.
    return timezone.now() - timedelta(days=365)


class Client(models.Model):
    # A business being monitored. Self-registered clients are created when
    # the first person with an email address at `domain` signs in, with the
    # domain as the name. Nothing is monitored until an admin approves the
    # client, which sets is_active and approved_at.
    id = models.AutoField(primary_key=True)
    name = models.CharField(
        max_length=255, unique=True, db_index=True, blank=False, null=False
    )
    is_active = models.BooleanField(default=False, db_index=True)
    # Someone has signed in with an email address at `domain`
    is_verified = models.BooleanField(default=False, db_index=True)
    # Most users the client may have; 0 for no limit
    max_seats = models.IntegerField(default=0)
    domain = models.CharField(max_length=255, db_index=True)
    created = models.DateTimeField(default=timezone.now, blank=True)
    # Null until the client is first approved. An inactive client with a
    # date here was turned off after approval rather than never approved.
    approved_at = models.DateTimeField(blank=True, null=True)
    approved_by = models.ForeignKey(
        CustomUser, on_delete=models.SET_NULL, blank=True, null=True, related_name="+"
    )

    @property
    def is_pending(self):
        return not self.is_active and self.approved_at is None

    def __str__(self):
        return self.name


class ClientUser(models.Model):
    # A user's membership of a client. The first user of a self-registered
    # client is its admin (user_type "clientAdmin"); coworkers who sign in
    # later wait here unapproved until that admin lets them in.
    user = models.OneToOneField(CustomUser, on_delete=models.CASCADE)
    client = models.ForeignKey(Client, on_delete=models.CASCADE)
    is_approved = models.BooleanField(default=False, db_index=True)
    approved_by = models.ForeignKey(
        CustomUser, on_delete=models.SET_NULL, blank=True, null=True, related_name="+"
    )
    # Set when the client's admin turned the request down, or removed the
    # member. The row is kept so that the user isn't set up again, and the
    # admins emailed again, the next time they visit. Approving clears it.
    declined_at = models.DateTimeField(blank=True, null=True)
    # Gets the email digest of new matches
    email_alerts = models.BooleanField(default=True)
    created = models.DateTimeField(default=timezone.now, blank=True)

    @property
    def is_admin(self):
        return self.is_approved and self.user.user_type == "clientAdmin"

    @property
    def is_declined(self):
        return not self.is_approved and self.declined_at is not None

    def __str__(self):
        return f"{self.user.email}"


def drop_client_admin(user_id):
    # "clientAdmin" is kept on the user, but it means admin of the client
    # they belong to. It goes when the membership does, so someone let back
    # in later, or joining another team, starts as a plain member.
    CustomUser.objects.filter(pk=user_id, user_type="clientAdmin").update(
        user_type="client"
    )


@receiver(post_delete, sender=ClientUser)
def membership_deleted(sender, instance, **kwargs):
    # Covers every way a membership goes: the admin, a deleted or
    # turned-down client, a script
    drop_client_admin(instance.user_id)


class OwnedDomain(models.Model):
    # A domain the client says is its own, besides Client.domain. Names under
    # it are never brand matches.
    client = models.ForeignKey(Client, on_delete=models.CASCADE)
    domain = models.CharField(max_length=255, db_index=True)
    added_by = models.ForeignKey(
        CustomUser, on_delete=models.SET_NULL, blank=True, null=True, related_name="+"
    )
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["client", "domain"], name="unique_client_owned_domain"
            )
        ]

    def __str__(self):
        return f"{self.client}: {self.domain}"


class Domain(models.Model):
    domain = models.CharField(max_length=255, primary_key=True)
    tld = models.CharField(max_length=255, blank=False, null=False, db_index=True)
    created = models.DateTimeField(auto_now_add=True, blank=True)
    is_new = models.BooleanField(default=True, blank=True, db_index=True)
    exp_date = models.DateTimeField(default=None, blank=True, null=True)

    def to_dict(self):
        return model_to_dict(self)

    def __str__(self):
        return self.domain


class NewDomain(models.Model):
    domain = models.CharField(max_length=255, primary_key=True)
    tld = models.CharField(max_length=255, blank=False, null=False, db_index=True)
    created = models.DateTimeField(auto_now_add=True, blank=True)
    is_processed = models.BooleanField(default=False, blank=True, db_index=True)
    is_expired = models.BooleanField(default=False, db_index=True)
    is_ignored = models.BooleanField(default=False, db_index=True)
    list_display = ["domain", "tld"]

    def to_dict(self):
        return model_to_dict(self)

    def __str__(self):
        return self.domain


class Search(models.Model):
    SEARCH_METHOD_CHOICES = (
        ("regex", "regex"),
        ("substring", "substring"),
        ("strdistance", "strdistance"),
        # Lookalikes of a name: `criteria` is the label of the client's
        # domain ("example" for example.com). See Watchman/brand.py.
        ("brand", "brand"),
    )

    id = models.AutoField(primary_key=True)
    client = models.ForeignKey(Client, on_delete=models.CASCADE)
    database = models.CharField(
        max_length=255, blank=True, null=True, default="newdomains", db_index=True
    )
    criteria = models.CharField(max_length=255)
    tolerance = models.IntegerField(default=0, blank=True, null=True)
    created = models.DateTimeField(auto_now_add=True)
    last_updated = models.DateTimeField(
        blank=True, null=True, default=one_year_ago
    )
    last_ran = models.DateTimeField(
        blank=True, null=True, default=one_year_ago
    )
    update_interval = models.IntegerField(
        default=1440, blank=True, null=True, db_index=True
    )  # in minutes
    is_active = models.BooleanField(default=True, blank=True, db_index=True)
    last_completed = models.DateTimeField(
        blank=True, null=True, default=one_year_ago
    )
    is_approved = models.BooleanField(default=True, blank=True, db_index=True)
    method = models.CharField(max_length=20, choices=SEARCH_METHOD_CHOICES)
    # When the search was first run over every name already collected. Null
    # for a new search, and cleared to make run_searches start it over (after
    # its criteria change, say). A search with a date here is only run
    # against names that arrive afterwards.
    backfilled_at = models.DateTimeField(blank=True, null=True)

    list_display = ["client", "method", "criteria"]

    def __str__(self):
        return f"{self.client}: {self.method}('{self.criteria}')"

    class Meta:
        verbose_name = "Search"
        verbose_name_plural = "Searches"


class Match(models.Model):
    id = models.AutoField(primary_key=True)
    domain = models.CharField(max_length=255, db_index=True)
    client = models.ForeignKey(Client, on_delete=models.CASCADE)
    is_new = models.BooleanField(default=True, blank=True, db_index=True)
    is_reviewed = models.BooleanField(default=False, blank=True, db_index=True)
    is_fp = models.BooleanField(default=False, blank=True, db_index=True)
    is_ignored = models.BooleanField(default=False, blank=True, db_index=True)
    is_public = models.BooleanField(default=False, blank=True, db_index=True)
    has_mx = models.BooleanField(default=False, blank=True, db_index=True)
    has_website = models.BooleanField(default=False, blank=True, db_index=True)
    created = models.DateTimeField(auto_now_add=True, blank=True)
    last_modified = models.DateTimeField(auto_now=True, blank=True)
    has_alerted = models.BooleanField(default=False, db_index=True)
    tlp = models.CharField(max_length=255, db_index=True, default="YELLOW")
    search = models.ForeignKey(Search, on_delete=models.CASCADE)
    # Why a brand search matched: "same name", "lookalike" or "contains"
    reason = models.CharField(max_length=32, blank=True, default="")

    def __str__(self):
        return f"{self.client}: {self.domain}"

    class Meta:
        verbose_name = "Match"
        verbose_name_plural = "Matches"


class ZoneList(models.Model):
    name = models.CharField(max_length=255, primary_key=True)
    update_interval = models.IntegerField(default=28800, blank=True, null=True)
    last_updated = models.DateTimeField(
        blank=True, null=True, default=one_year_ago
    )
    last_completed = models.DateTimeField(
        blank=True, null=True, default=one_year_ago
    )
    last_diffed = models.DateTimeField(
        blank=True, null=True, default=one_year_ago
    )
    last_error = models.DateTimeField(
        blank=True, null=True, default=one_year_ago
    )
    error_message = models.TextField(blank=True, null=True)
    status = models.CharField(
        max_length=32, default="unknown", blank=True, null=True, db_index=True
    )
    enabled = models.BooleanField(default=True, db_index=True)

    url = models.CharField(max_length=255, blank=True, null=True)
    list_display = ["name", "last_updated", "update_interval"]

    def __str__(self):
        return self.name


class WhoisRecord(models.Model):
    domain = models.ForeignKey(Domain, on_delete=models.CASCADE)
    created = models.DateTimeField(auto_now_add=True)
    last_updated = models.DateTimeField(auto_now=True)


class MXRecord(models.Model):
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    record = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    domain = models.ForeignKey(Domain, on_delete=models.CASCADE, db_index=True)
    ip = models.GenericIPAddressField(db_index=True, blank=True, null=True)

    def __str__(self):
        return f"{self.record}: {self.ip}"


class AlertConfig(models.Model):
    ALERT_TYPE_CHOICES = (
        ("slack", "slack"),
        ("slackWebhook", "slackWebhook"),
        ("email", "email"),
        ("gmail", "gmail"),
        # One email per run listing the client's new matches, sent through
        # the site's own mail settings to its users. No settings needed.
        ("emailDigest", "emailDigest"),
        # ("s3", "s3"),
    )
    alert_type = models.CharField(
        max_length=255, db_index=True, choices=ALERT_TYPE_CHOICES
    )
    client = models.ForeignKey(Client, on_delete=models.CASCADE)
    created = models.DateTimeField(auto_now_add=True)
    last_updated = models.DateTimeField(auto_now=True)
    last_run = models.DateTimeField(auto_now_add=True, blank=True)
    last_completed = models.DateTimeField(auto_now_add=True, blank=True)
    enabled = models.BooleanField(default=True, db_index=True)
    settings = models.JSONField(blank=True, default=dict)

    def __str__(self):
        return f"{self.client}: {self.alert_type}"


class WebPage(models.Model):
    domain = models.ForeignKey(Domain, on_delete=models.CASCADE)
    fqdn = models.CharField(max_length=255, db_index=True, blank=True, null=True)
    page = models.CharField(db_index=True, blank=True, null=True)
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    md5 = models.CharField(max_length=32, db_index=True, blank=True, null=True)
    size = models.IntegerField(default=0, db_index=True, blank=True, null=True)
    status_code = models.IntegerField(default=0, db_index=True, blank=True, null=True)
    ip = models.GenericIPAddressField(db_index=True, blank=True, null=True)


class PingRecord(models.Model):
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    domain = models.ForeignKey(Domain, on_delete=models.CASCADE)
    fqdn = models.CharField(max_length=255, db_index=True, blank=True, null=True)
    ip = models.GenericIPAddressField(db_index=True, blank=True, null=True)
    alive = models.BooleanField(default=True, db_index=True)


class ActorRecord(models.Model):
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    ip = models.GenericIPAddressField(db_index=True, blank=True, null=True)
    email = models.CharField(max_length=255, db_index=True, blank=True, null=True)
    first_name = models.CharField(max_length=255, db_index=True, blank=True, null=True)
    last_name = models.CharField(max_length=255, db_index=True, blank=True, null=True)


class Watch(models.Model):
    WATCH_TYPE_CHOICES = (
        ("has-mx", "has-mx"),
        ("http200", "http200"),
        ("resolves", "resolves"),
    )
    watch_type = models.CharField(
        max_length=255, db_index=True, choices=WATCH_TYPE_CHOICES
    )
    target = models.CharField(max_length=255, db_index=True)
    expected = models.CharField(max_length=255)
    config = models.JSONField(blank=True, null=True)
    client = models.ForeignKey(Client, on_delete=models.CASCADE)
    last_updated = models.DateTimeField(
        blank=True, null=True, default=one_year_ago
    )
    last_ran = models.DateTimeField(
        blank=True, null=True, default=one_year_ago
    )
    update_interval = models.IntegerField(
        default=1440, blank=True, null=True, db_index=True
    )  # in minutes
    is_active = models.BooleanField(default=True, blank=True, db_index=True)
    last_completed = models.DateTimeField(
        blank=True, null=True, default=one_year_ago
    )
    is_approved = models.BooleanField(default=True, blank=True, db_index=True)
    last_error = models.DateTimeField(
        blank=True, null=True, default=one_year_ago
    )
    error_message = models.TextField(blank=True, null=True)
    status = models.CharField(
        max_length=32, default="unknown", blank=True, null=True, db_index=True
    )

    class Meta:
        verbose_name = "Watch"
        verbose_name_plural = "Watches"


class WatchResult(models.Model):
    watch = models.ForeignKey(Watch, on_delete=models.CASCADE)
    hit = models.CharField(max_length=255, db_index=True)
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    is_new = models.BooleanField(default=True, blank=True, db_index=True)
    is_reviewed = models.BooleanField(default=False, blank=True, db_index=True)
    is_fp = models.BooleanField(default=False, blank=True, db_index=True)


class ZoneFiles(models.Model):
    models.AutoField(primary_key=True)
    zone = models.CharField(max_length=255, db_index=True)
    bucket_name = models.CharField(max_length=255, db_index=True)
    object_name = models.CharField(max_length=255, db_index=True)
    created = models.DateTimeField(auto_now_add=True, db_index=True)


class DomainLists(models.Model):
    models.AutoField(primary_key=True)
    zone = models.CharField(max_length=255, db_index=True)
    bucket_name = models.CharField(max_length=255, db_index=True)
    object_name = models.CharField(max_length=255, db_index=True)
    created = models.DateTimeField(auto_now_add=True, db_index=True)


class NewDomainLists(models.Model):
    models.AutoField(primary_key=True)
    zone = models.CharField(max_length=255, db_index=True)
    bucket_name = models.CharField(max_length=255, db_index=True)
    object_name = models.CharField(max_length=255, db_index=True)
    created = models.DateTimeField(auto_now_add=True, db_index=True)


class CTLog(models.Model):
    # A Certificate Transparency log from Chrome's log list, and how far
    # ingest_certs has read into it.
    log_id = models.CharField(max_length=64, primary_key=True)
    name = models.CharField(max_length=255, db_index=True)
    operator = models.CharField(max_length=255, blank=True, default="")
    url = models.CharField(max_length=255)
    is_tiled = models.BooleanField(default=False)
    # Set false in the admin to stop reading a log
    enabled = models.BooleanField(default=True, db_index=True)
    # False once the log drops off the list of logs accepting new certs
    is_current = models.BooleanField(default=True, db_index=True)
    # Index of the next entry to read; null until the log is first read
    position = models.BigIntegerField(blank=True, null=True)
    tree_size = models.BigIntegerField(default=0)
    # Entries passed over because the log grew by more than one run reads
    entries_skipped = models.BigIntegerField(default=0)
    status = models.CharField(max_length=32, default="new", db_index=True)
    last_updated = models.DateTimeField(blank=True, null=True)
    last_error = models.DateTimeField(blank=True, null=True)
    error_message = models.TextField(blank=True, null=True)

    class Meta:
        verbose_name = "CT log"

    def __str__(self):
        return self.name


class NewCert(models.Model):
    # A hostname from a newly logged certificate. One row per hostname, with
    # the details of the first certificate it was seen on.
    name = models.CharField(max_length=255, primary_key=True)
    tld = models.CharField(max_length=63, db_index=True)
    is_wildcard = models.BooleanField(default=False)
    issuer = models.CharField(max_length=255, blank=True, default="")
    serial = models.CharField(max_length=64, blank=True, default="")
    not_before = models.DateTimeField(blank=True, null=True)
    not_after = models.DateTimeField(blank=True, null=True)
    is_precert = models.BooleanField(default=False)
    log = models.CharField(max_length=255, blank=True, default="")
    log_index = models.BigIntegerField(blank=True, null=True)
    logged_at = models.DateTimeField(blank=True, null=True)
    created = models.DateTimeField(auto_now_add=True, blank=True, db_index=True)
    is_processed = models.BooleanField(default=False, blank=True, db_index=True)
    is_expired = models.BooleanField(default=False, db_index=True)
    is_ignored = models.BooleanField(default=False, db_index=True)

    class Meta:
        verbose_name = "New cert"

    def to_dict(self):
        return model_to_dict(self)

    def __str__(self):
        return self.name
