import re
import logging
import glob
import os
import dns.resolver
import socket
import requests
import boto3
import io
from tempfile import NamedTemporaryFile
from time import time, sleep
from django.db import IntegrityError
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.conf import settings
from Levenshtein import distance
from django.utils import timezone
from datetime import timedelta, datetime
from selenium import webdriver
from Watchman.models import (
    NewDomain,
    NewCert,
    Match,
    Search,
    AlertConfig,
    DomainLists,
    OwnedDomain,
    ClientUser,
)
from Watchman.brand import BrandMatcher
from accounts.email_domains import registrable_domain
from Watchman.alerts.slackAlert import sendSlackMessage, sendSlackWebhook
from Watchman.alerts.email import send_email
from Watchman.settings import (
    BASE_URL,
    ENABLE_WEB_SCREENSHOT,
    AWS_ACCESS_KEY_ID,
    AWS_SECRET_ACCESS_KEY,
    AWS_REGION_NAME,
    I_UNDERSTAND_THIS_IS_DANGEROUS,
    NEWDOMAIN_BUCKET_NAME,
    MIN_DOMAIN_LIST_LENGTH,
)
from Watchman.enrichments.vt import VT


# fail-safe to exit a loop -- should be unnecessary
MAX_ITERATIONS = 11000000000


logger = logging.getLogger(__name__)


def has_website(domain, timeout=3):
    try_list = [
        f"http://{domain}",
        f"https://{domain}",
        f"http://www.{domain}",
        f"https://www.{domain}",
    ]
    for url in try_list:
        try:
            response = requests.get(url, timeout=timeout)
            response.raise_for_status()
            return True
        except Exception as e:
            # logger.warn(f"Unable to fetch {url}")
            logger.warn(f"Exception: {e}")
    return False


def has_mx(domain):
    try:
        for x in dns.resolver.resolve(domain, "MX"):
            return True
    except dns.resolver.NoAnswer:
        logger.warning("No answer")
    except dns.resolver.NoNameservers:
        logger.warning("No nameservers")
    except dns.resolver.NXDOMAIN:
        logger.warning("No such domain")

    try:
        # check the VT lookup for MX records
        last_dns_records = (
            VT().lookup_domain(domain).get("attributes").get("last_dns_records")
        )
        return any(rec.get("type") == "MX" for rec in last_dns_records)
    except requests.exceptions.HTTPError as e:
        logger.warning(f"HTTP Error: {e}")
    return False


def get_mx(domain):
    mx_records = []
    for x in dns.resolver.resolve(domain, "MX"):
        mx_records.append(x.to_text())

    # todo check VT and add any records
    return mx_records


def has_ip(fqdn):
    try:
        ans = dns.resolver.resolve(fqdn)
        return True
    except dns.resolver.NXDOMAIN as e:
        logger.error(e)
    return False


def get_ip_list(fqdn):
    try:
        ans = dns.resolver.resolve(fqdn)
        return ans.rrset
    except dns.resolver.NXDOMAIN as e:
        logger.error(e)

    return None


def clean_temp():
    current_time = time()
    for f in glob.glob(f"{settings.TEMP_DIR}/*txt"):
        time_delta_days = (current_time - os.path.getmtime(f)) / (60 * 60 * 24)
        if time_delta_days > settings.MAX_TEMP_AGE:
            logger.info(f"deleting: {f}")
            os.remove(f)


def expire_new():
    threshold = timezone.now() - timedelta(days=settings.MAX_NEW_AGE)
    old = NewDomain.objects.filter(created__lt=threshold, is_expired=False)
    for m in old.iterator():
        try:
            logger.info(f"{m.domain} {m.created}")
            m.is_expired = True
            m.save()
        except Exception as e:
            logger.error(e)


def purge_new():
    threshold = timezone.now() - timedelta(days=settings.MAX_NEW_AGE)
    NewDomain.objects.filter(created__lt=threshold).delete()
    # Cert names arrive in far greater numbers, so they're kept for less time
    threshold = timezone.now() - timedelta(days=settings.CT_MAX_CERT_AGE)
    NewCert.objects.filter(created__lt=threshold).delete()


def diff_zone(zone):
    logger.info(f"diffing zone {zone}")
    try:
        zone.status = "diffing"
        zone.last_updated = timezone.now()
        zone.save()

        oldfile, newfile = getZonefiles(zone.name)
        domain_list = diff_files(oldfile, newfile)
        logger.info("converting list to strings")
        domain_list = [byte.decode("utf-8") for byte in domain_list]
        logger.info("about to diff")
        load_diff(domain_list, zone=zone)
        logger.info("done diffing. settings status good")
        zone.status = "good"
        now = timezone.now()
        zone.last_updated = now
        zone.last_completed = now
        zone.last_diffed = now
        zone.save()
        logger.info(f"DONE zone={zone.name}")

    except Exception as e:
        logger.error(e)
        zone.last_error = timezone.now()
        zone.error_message = f"{e}"
        zone.status = "error"
        zone.save()


def run_search(method, criteria, target_list, tolerance=None, search=None):
    # Returns the names in target_list that match. For a "brand" search pass
    # the Search too, so names under its client's own domains are left out.
    match = get_matcher(method, criteria, tolerance=tolerance, search=search)
    if match is None:
        return
    logger.info(f"running search: {method} {criteria}")
    return match.run(target_list)


def get_matcher(method, criteria, tolerance=None, search=None):
    if f"{method}" == "substring":
        return MatchSubString(criteria)
    elif f"{method}" == "regex":
        return MatchRegEx(criteria)
    elif f"{method}" == "strdistance":
        return MatchEditDistance(criteria, tolerance=tolerance)
    elif f"{method}" == "brand":
        return MatchBrand(criteria, own_domains=own_domains(search.client) if search else ())
    logging.error(f"No match for {method}")
    return None


def own_domains(client):
    # The client's domain and any others it has said are its own
    owned = set(
        OwnedDomain.objects.filter(client=client).values_list("domain", flat=True)
    )
    if client.domain:
        owned.add(registrable_domain(client.domain) or client.domain.lower())
    return owned


def save_hits(search, hits, enrich_budget=None, reasons=None):
    # Saves a Match for each hit. A new match is enriched (MX and website
    # lookups, which can take seconds each) unless enrich_budget has run out;
    # None means no limit. Returns (matches enriched, new matches left
    # without the lookups). reasons maps a hit to why it matched.
    enriched = 0
    unenriched = 0
    for h in hits:
        try:
            db_hit, created = Match.objects.get_or_create(
                domain=h,
                client=search.client,
                search=search,
                defaults={
                    "last_modified": timezone.now(),
                    "reason": (reasons or {}).get(h, ""),
                },
            )
            if created and enrich_budget is not None and enriched >= enrich_budget:
                unenriched += 1
            elif created:
                # Do these enrichments after the record is created so that an error doesn't drop the record
                enriched += 1
                db_hit.has_mx = has_mx(h)
                db_hit.has_website = has_website(h)
                db_hit.save()

        except Exception as e:
            # logger.error(e)
            error = f"{e}"
    return enriched, unenriched


DOMAIN_DATABASES = ["newdomains", "all"]


def cert_databases():
    # "newcerts" searches see cert names only, "all" and "newdomains" see
    # domains and cert names. CT_MATCH_NEWDOMAIN_SEARCHES set false leaves
    # "newdomains" searches out.
    databases = ["newcerts", "all"]
    if settings.CT_MATCH_NEWDOMAIN_SEARCHES:
        databases.append("newdomains")
    return databases


def runnable_searches():
    # Searches that are switched on and belong to a client that has been
    # approved. A self-registered client isn't monitored until then.
    return Search.objects.filter(
        is_active=True, is_approved=True, client__is_active=True
    ).select_related("client")


class SearchRun:
    # Runs a list of searches over names fed to it in chunks, keeping one
    # matcher per search and the count of matches left without MX and
    # website lookups.
    def __init__(self, search_list, enrich_budget=None):
        self.matchers = []
        for s in search_list:
            matcher = get_matcher(s.method, s.criteria, tolerance=s.tolerance, search=s)
            if matcher is not None:
                self.matchers.append((s, matcher))
        self.budget = enrich_budget
        self.skipped_enrichment = 0

    def search(self, names):
        for s, matcher in self.matchers:
            hits = matcher.run(names) or []
            if not hits:
                continue
            enriched, unenriched = save_hits(
                s, hits, enrich_budget=self.budget, reasons=getattr(matcher, "reasons", None)
            )
            if self.budget is not None:
                self.budget -= enriched
            self.skipped_enrichment += unenriched

    def warn_skipped(self):
        if self.skipped_enrichment:
            logger.warning(
                f"{self.skipped_enrichment} matches saved without MX and website "
                f"lookups (CT_MAX_ENRICH_PER_RUN is {settings.CT_MAX_ENRICH_PER_RUN})"
            )


def chunked(names, chunk_size):
    chunk = []
    for name in names:
        chunk.append(name)
        if len(chunk) >= chunk_size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def run_searches():
    # Each search is run once over every name already collected (its
    # backfill), and from then on only over names that arrive later. Before,
    # every search re-read every new domain on every run, which grew with
    # each client added.
    logging.info("Running Searches")
    run_domain_searches()
    run_cert_searches()
    backfill_searches()


def run_domain_searches(chunk_size=50000):
    # Match newly registered domains that no search has seen yet, then mark
    # them processed.
    search_list = list(
        runnable_searches().filter(
            database__in=DOMAIN_DATABASES, backfilled_at__isnull=False
        )
    )
    if not search_list:
        # Leave domains unprocessed. A search added later reads every
        # unexpired domain in its backfill anyway.
        return 0
    logger.info(f"Running {len(search_list)} newdomain searches")
    pending = NewDomain.objects.filter(is_processed=False, is_expired=False)
    names = pending.values_list("domain", flat=True).order_by("domain")
    run = SearchRun(search_list)
    count = 0
    for chunk in chunked(names.iterator(chunk_size=1000), chunk_size):
        run.search(chunk)
        NewDomain.objects.filter(domain__in=chunk).update(is_processed=True)
        count += len(chunk)
    mark_completed(search_list)
    logger.info(f"Searched {count} new domains")
    return count


def run_cert_searches(chunk_size=50000):
    # Match hostnames from newly logged certificates. Every search that has
    # had its backfill runs against them; see cert_databases() for which.
    # Each name is searched once, then marked processed.
    search_list = list(
        runnable_searches().filter(
            database__in=cert_databases(), backfilled_at__isnull=False
        )
    )
    if not search_list:
        # Leave names unprocessed so the first search added sees the backlog
        return 0

    logger.info(f"Running {len(search_list)} newcert searches")
    pending = NewCert.objects.filter(
        is_processed=False, is_ignored=False, created__lte=timezone.now()
    )
    names = pending.values_list("name", flat=True).order_by("name")
    # Cert names produce far more matches than new domains, and each MX and
    # website lookup can take seconds, so only this many matches per run are
    # enriched. The rest are saved without the lookups.
    run = SearchRun(search_list, enrich_budget=settings.CT_MAX_ENRICH_PER_RUN)
    count = 0
    for chunk in chunked(names.iterator(chunk_size=1000), chunk_size):
        run.search(chunk)
        NewCert.objects.filter(name__in=chunk).update(is_processed=True)
        count += len(chunk)
    run.warn_skipped()
    mark_completed(search_list)
    logger.info(f"Searched {count} new cert names")
    return count


def mark_completed(search_list):
    # Searches run on every run_searches now: each new name is read once by
    # every search, so a search can't sit a run out (Search.update_interval
    # no longer applies). last_completed still says when one last ran.
    Search.objects.filter(pk__in=[s.pk for s in search_list]).update(
        last_completed=timezone.now()
    )


def backfill_searches(chunk_size=50000):
    # Run searches that have never been run (new ones, and ones whose
    # backfilled_at was cleared) over every name already collected, so a new
    # client sees the lookalikes registered before it signed up. All of them
    # share one pass over the names.
    started = timezone.now()
    search_list = list(runnable_searches().filter(backfilled_at__isnull=True))
    if not search_list:
        return 0
    logger.info(f"Backfilling {len(search_list)} new searches")
    # One client's first run can match hundreds of names, so the lookups are
    # capped here as they are for cert names.
    budget = settings.CT_MAX_ENRICH_PER_RUN

    domain_searches = [s for s in search_list if s.database in DOMAIN_DATABASES]
    if domain_searches:
        run = SearchRun(domain_searches, enrich_budget=budget)
        names = (
            NewDomain.objects.filter(is_expired=False, is_ignored=False)
            .values_list("domain", flat=True)
            .order_by("domain")
        )
        for chunk in chunked(names.iterator(chunk_size=1000), chunk_size):
            run.search(chunk)
        run.warn_skipped()
        budget = run.budget

    databases = cert_databases()
    cert_searches = [s for s in search_list if s.database in databases]
    if cert_searches:
        run = SearchRun(cert_searches, enrich_budget=budget)
        names = (
            NewCert.objects.filter(is_ignored=False)
            .values_list("name", flat=True)
            .order_by("name")
        )
        for chunk in chunked(names.iterator(chunk_size=1000), chunk_size):
            run.search(chunk)
        run.warn_skipped()

    # Names that arrived during the backfill are still unprocessed, so the
    # next run's incremental pass covers them.
    Search.objects.filter(pk__in=[s.pk for s in search_list]).update(
        backfilled_at=started, last_completed=timezone.now()
    )
    return len(search_list)


def load_diff(domain_list, zone):
    logger.info(f"Diffing {zone.name} with {len(domain_list)} domains")
    count = 0
    for domain in domain_list:
        try:
            NewDomain.objects.create(domain=domain, tld=zone)
            count += 1
            if count % 10000 == 0:
                logger.info(f"count: {count} of {len(domain_list)} *{zone}* domains")

        except (ValueError, IntegrityError) as e:
            # logging.debug(e, exc_info=True)
            continue

    if len(domain_list) > MIN_DOMAIN_LIST_LENGTH:
        # write the new domains to an S3 bucket
        logger.info(f"Uploading {len(domain_list)} domains to S3")
        S3 = boto3.client(
            "s3",
            region_name=AWS_REGION_NAME,
            aws_access_key_id=AWS_ACCESS_KEY_ID,
            aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
        )

        filename = f"{timezone.now():%Y%m%d}-{zone}.txt"
        S3.put_object(
            Body="\n".join(domain_list), Bucket=NEWDOMAIN_BUCKET_NAME, Key=filename
        )


# Get the two most recent zonfiles of type=zone from S3
def getZonefiles(zone):
    logger.info("Getting zone files for %s", zone)
    S3 = boto3.client(
        "s3",
        region_name=AWS_REGION_NAME,
        aws_access_key_id=AWS_ACCESS_KEY_ID,
        aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
    )
    results = DomainLists.objects.filter(zone=zone).order_by("-id")[:2]
    # zone_count = DomainLists.objects.filter(zone=zone).count()

    if len(results) < 2:
        # if there aren't at least two zone lists, we can't generate a diff
        logger.info("Not enough zonefiles to diff")
        return io.BytesIO(), io.BytesIO()

    current = S3.get_object(Bucket=results[0].bucket_name, Key=results[0].object_name)
    last = S3.get_object(Bucket=results[1].bucket_name, Key=results[1].object_name)
    return io.BytesIO(last["Body"].read()), io.BytesIO(current["Body"].read())


def diff_lists(oldlist, newlist):
    return list(set(newlist) - set(oldlist))


def memory_diff_files(old_file, new_file):
    try:
        old = old_file.read().split()
        new = new_file.read().split()
        return diff_lists(old, new)
    except IOError as e:
        logging.error(e, exc_info=True)


# diff two sorted files
def diff_files(old_file, new_file):
    count = 0
    new_list = []
    old = old_file.readline().strip()
    new = new_file.readline().strip()
    while len(old) > 0:
        if old == new:
            old = old_file.readline().strip()
            new = new_file.readline().strip()
        elif new < old:
            new_list.append(new)
            new = new_file.readline().strip()
        else:
            old = old_file.readline().strip()

        count += 1
        if count > MAX_ITERATIONS:
            logging.warning("MAX ITERATIONS HIT. Quitting")
            break
        if len(new) < 1:
            break

    new_list.append(new)
    for line in new_file:
        new_list.append(line.strip())

    return new_list


class MatchMethod:
    def __init__(self, criteria):
        self.name = None
        self.criteria = None

    def run(self, target_list):
        raise NotImplementedError("Must override method")

    def update_matches(self, hit_list):
        logger.info("hitlist")


# this is a stupid way for substring...
class MatchSubString(MatchMethod):
    def __init__(self, criteria):
        self.name = "substring"
        self.criteria = criteria.lower()

    def run(self, target_list):
        hit_list = []
        for target in target_list:
            if self.criteria in target:
                hit_list.append(target)
        return hit_list


class MatchRegEx(MatchMethod):
    def __init__(self, criteria):
        self.name = "regex"
        self.criteria = criteria
        self.regex = re.compile(criteria, re.IGNORECASE)

    def run(self, target_list):
        hit_list = []
        for target in target_list:
            m = self.regex.match(target)
            if m:
                hit_list.append(target)

        return hit_list


class MatchEditDistance(MatchMethod):
    def __init__(self, criteria, tolerance=42):
        self.name = "edit_distance"
        self.criteria = criteria
        self.tolerance = tolerance

    def run(self, target_list):
        hit_list = []
        for target in target_list:
            if distance(target, self.criteria) < self.tolerance:
                hit_list.append(target)
        return hit_list


class MatchBrand(MatchMethod):
    # Lookalikes of a client's domain label; see Watchman/brand.py.
    # self.reasons says why each hit of the last run matched.
    def __init__(self, criteria, own_domains=()):
        self.name = "brand"
        self.criteria = criteria
        self.matcher = BrandMatcher(criteria, own_domains=own_domains)
        self.reasons = {}

    def run(self, target_list):
        self.reasons = {}
        check = self.matcher.check
        for target in target_list:
            reason = check(target)
            if reason:
                self.reasons[target] = reason
        return list(self.reasons)


def build_message(match):
    # see https://api.slack.com/messaging/webhooks
    domain = match.domain
    now = timezone.now().isoformat()
    ref_url = f"{BASE_URL}/api/hits/?id={match.id}&enrich=True"

    try:
        vt_data = VT().lookup_domain(domain)
        reputation = vt_data.get("attributes").get("reputation")
        registrar = vt_data.get("attributes").get("registrar")
        vt_epoch = vt_data.get("attributes").get("creation_date")
        creation_date = datetime.fromtimestamp(int(vt_epoch)).isoformat()
        threat_severity_level = (
            vt_data.get("attributes")
            .get("threat_severity")
            .get("threat_severity_level")
        )
        vt_data["status"] = "okay"
    except Exception as e:
        logger.debug("Failed to build vt_message", exc_info=True)
        vt_data = {}
        vt_data["status"] = "error"
        reputation = "Unknown"
        registrar = "Unknown"
        creation_date = "Unknown"
        threat_severity_level = "Unknown"

    text = (
        f"*[WATCHMAN ALERT] Imposter Domain Detected at {now}* \n"
        f"Match Detected on: `{domain}`\n"
        f"Detection Type: {match.search.method}\n"
        f"- Registrar: {registrar}\n"
        f"- Creation Date: {creation_date}\n"
        f"- has_website: {has_website(domain)}\n"
        f"- has_mx: {has_mx(domain)}\n"
        f"- reputation:  {reputation}\n"
        f"- threat_severity_level: {threat_severity_level}\n"
        f"For more information: {ref_url}"
    )

    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]

    return text, blocks


def run_alerts():
    # Matches wait for an alert until their client is approved, and ones the
    # client has dismissed are never sent. A match is marked alerted only
    # once every one of its client's alerts went out, digest included; a
    # failure leaves it for the next run, and one client's broken alert
    # (a revoked Slack webhook, say) doesn't stop anyone else's.
    pending = Match.objects.filter(
        has_alerted=False, is_fp=False, is_ignored=False, client__is_active=True
    ).select_related("client", "search")
    digests = {}
    for m in pending:
        has_error = False
        in_digest = False
        config_list = (
            AlertConfig.objects.filter(client=m.client).filter(enabled=True).all()
        )
        for config in config_list:
            if config.alert_type == "emailDigest":
                # Sent once per client after the loop; no per-match lookups
                in_digest = True
                continue
            try:
                send_alert(config, m)
            except Exception:
                logger.error(
                    f"{config.alert_type} alert for {m} failed", exc_info=True
                )
                has_error = True

        if has_error:
            continue
        if in_digest:
            digests.setdefault(m.client, []).append(m)
        else:
            m.has_alerted = True
            m.save()

    for client, matches in digests.items():
        try:
            send_digest(client, matches)
        except Exception:
            logger.error(f"Failed to send the match digest for {client}", exc_info=True)
            continue
        Match.objects.filter(pk__in=[m.pk for m in matches]).update(has_alerted=True)


def send_alert(config, m):
    # One alert of one match. Raises when it couldn't be sent.
    message, blocks = build_message(m)
    if config.alert_type == "slack":
        logger.info("alert type = slackmsg")
        sendSlackMessage(config.settings["apikey"], config.settings["channel"], message)
    elif config.alert_type == "slackWebhook":
        logger.info("slackwebhook")
        sendSlackWebhook(config.settings["webhook"], message, blocks)
    elif config.alert_type == "gmail":
        logger.info("fixme: alert type = gmail")
    elif config.alert_type == "email":
        logger.info("alert type = email")
        send_email(config.settings, message)
    elif config.alert_type == "s3":
        logger.info("fixme: alert type = s3")
    else:
        raise ValueError(f"Unhandled alert type: {config.alert_type}")


DIGEST_MAX_MATCHES = 50


def send_digest(client, matches):
    # One email listing the client's new matches, to each of its users who
    # hasn't turned the digest off. Returns the number of recipients.
    recipients = list(
        ClientUser.objects.filter(
            client=client, is_approved=True, email_alerts=True, user__is_active=True
        ).values_list("user__email", flat=True)
    )
    if not recipients or not matches:
        return 0
    matches = sorted(matches, key=lambda m: m.domain)
    count = len(matches)
    context = {
        "client": client,
        "matches": matches[:DIGEST_MAX_MATCHES],
        "count": count,
        "more": max(count - DIGEST_MAX_MATCHES, 0),
        "base_url": settings.BASE_URL,
    }
    subject = (
        f"Watchman: {count} new lookalike{'s' if count != 1 else ''} of {client.domain or client.name}"
    )
    body = render_to_string("email/digest.txt", context)
    # One message each, so users don't see each other's addresses
    for recipient in recipients:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [recipient])
    return len(recipients)


def screenshot_url(url, sleep_time=1):
    if ENABLE_WEB_SCREENSHOT and I_UNDERSTAND_THIS_IS_DANGEROUS:
        logging.warning("Screenshots are dangerous. Don't do this")
        # fixme #this is unsafe
        # selenium is nice but we need ephmeral instance2
        # https://dev.to/shadow_b/capturing-full-webpage-screenshots-with-selenium-in-python-a-step-by-step-guide-187f
        # https://pytutorial.com/exploring-different-ways-to-capture-web-page-screenshots-in-python/#google_vignette
        driver = webdriver.Firefox()
        driver.get(url)
        sleep(sleep_time)
        return driver.get_screenshot_as_png()


# New-domain lists are written by load_diff as YYYYMMDD-<zone>.txt
NEWDOMAIN_FILE_RE = re.compile(r"^\d{8}-[A-Za-z0-9.-]+\.txt$")


def get_s3_client():
    return boto3.client(
        "s3",
        region_name=AWS_REGION_NAME,
        aws_access_key_id=AWS_ACCESS_KEY_ID,
        aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
    )


def list_newdomain_files(day):
    # Return the new-domain list objects written on day (a date)
    S3 = get_s3_client()
    paginator = S3.get_paginator("list_objects_v2")
    files = []
    for page in paginator.paginate(
        Bucket=NEWDOMAIN_BUCKET_NAME, Prefix=f"{day:%Y%m%d}-"
    ):
        for obj in page.get("Contents", []):
            if not NEWDOMAIN_FILE_RE.match(obj["Key"]):
                continue
            files.append(
                {
                    "key": obj["Key"],
                    "zone": obj["Key"][9:-4],
                    "size": obj["Size"],
                    "last_modified": obj["LastModified"],
                }
            )
    return sorted(files, key=lambda f: f["zone"])


def latest_newdomain_files(max_days=14):
    # Walk back from today until a day with new-domain lists is found
    today = timezone.now().date()
    for offset in range(max_days):
        day = today - timedelta(days=offset)
        files = list_newdomain_files(day)
        if files:
            return day, files
    return None, []


def newdomain_file_url(key, expires=3600):
    S3 = get_s3_client()
    return S3.generate_presigned_url(
        "get_object",
        Params={"Bucket": NEWDOMAIN_BUCKET_NAME, "Key": key},
        ExpiresIn=expires,
    )
