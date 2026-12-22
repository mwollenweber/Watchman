# Watchman

Watchman watches newly registered domains for lookalikes of the domains you care about, so you hear about phishing and impersonation domains when they're registered instead of after they're used against you.

Each day it downloads the gTLD zone files from ICANN's [Centralized Zone Data Service](https://czds.icann.org/) (CZDS), diffs them against the previous day to find newly registered domains, runs your searches against them, and alerts you on Slack or email about anything that matches.

More background: [Watchman slides](https://docs.google.com/presentation/d/10TtlZO01WfJo9raF-ShS06m5bak1NSG1/edit#slide=id.g324938c8159_1_85)

## How it works

```
ICANN CZDS ──download──▶ zone file ──▶ S3 (domain lists)
                              │
                     diff vs. previous day
                              │
                              ▼
                    new domains (Postgres) ──▶ S3 (new-domain lists)
                              │
                     run_searches (substring / regex / edit distance)
                              │
                              ▼
                     matches ──enrich (MX, website, VirusTotal)──▶ alerts (Slack, email)
```

`run-daily.sh` runs the whole pipeline: `update_zone` → `ingest_certs` → `run_searches` → `run_alerts` → `purge_new`. Results are managed in the Django admin.

It also reads newly issued TLS certificates from the Certificate Transparency logs, which catches hostnames the zone files can't show: subdomains, and domains under TLDs that aren't in CZDS. See [New certificates](#new-certificates).

## Requirements

- Linux (Debian/Ubuntu or Amazon Linux) or macOS for development
- Python 3.12+ (the install scripts install it if it's missing)
- PostgreSQL 15+ and Redis (installed by `install.sh`)
- An [ICANN CZDS](https://czds.icann.org/) account with approved access to the zones you want to watch
- AWS credentials and two S3 buckets: one for full domain lists, one for new-domain lists
- Optional: a [VirusTotal](https://www.virustotal.com/) API key to enrich alerts

![ICANN CZDS](images/icann1.png)

Request zone access in CZDS before installing. Approval is per zone and can take days; Watchman can only download zones you've been approved for.

![CZDS zone access](images/icann_zones.png)

## Install

```bash
git clone https://github.com/mwollenweber/Watchman.git
cd Watchman
cp example-config.rc config.rc
```

Edit `config.rc` (see [Configuration](#configuration)), then:

```bash
./install.sh
```

`install.sh` installs Postgres and Redis, creates the database and user, builds the Python virtualenv in `./env`, runs migrations, loads the zone list from CZDS, enables the zones in `ENABLED_ZONES`, and asks for the email address of the first admin user.

### Web-only host

The daily ingest needs a large instance that is expensive to keep running, so production starts it once a day and stops it when the run finishes (see [docs/production-aws.md](docs/production-aws.md)). To keep the site, admin, and API reachable the rest of the time, install the web service on its own small host. On a systemd host:

```bash
sudo ./install-web.sh --config prod.rc
```

`install-web.sh` installs Python if needed, builds `./env`, collects static files, runs migrations, and installs `watchman-web.service`, which runs the site under gunicorn as the user who ran sudo and starts on boot. It installs nothing else: no Postgres, no Redis, no daily run. `DBHOST` in the config must point at a database that is up whenever this host is, such as RDS or a database instance shared with the ingest host; the installer warns if it is `localhost`.

The service runs with `DEBUG` off. That requires `DJANGO_SECRET_KEY`, which the installer generates and appends to the config file if it is missing. The host in `BASE_URL` is accepted automatically; add other hostnames to `ALLOWED_HOSTS`. `WEB_BIND` (default `0.0.0.0:8000`) and `WEB_WORKERS` (default 3) control gunicorn. Behind a load balancer that terminates TLS, set `USE_X_FORWARDED_PROTO='true'`. That setting also makes sign-in count its limits against the address in the balancer's `X-Forwarded-For` header. With a CDN in front of the balancer as well, set `TRUSTED_PROXY_COUNT='2'`, or every user behind one CDN node shares one allowance of login codes. If gunicorn listens on a unix socket and that header isn't trusted or sent, requests carry no client address: sign-in still works, but every request then shares one allowance of login codes (`LOGIN_CODE_MAX_PER_HOUR_PER_IP`) and the log says so.

| Option | Effect |
| --- | --- |
| `--config FILE` | Config file for the service (default `config.rc`) |
| `--user USER` | User the service runs as (default: the user who ran sudo) |
| `--dry-run` | Print the unit file without changing anything |
| `--uninstall` | Stop, disable, and remove the service |

```bash
systemctl status watchman-web        # is it up
journalctl -u watchman-web -f        # follow logs
sudo systemctl restart watchman-web  # after ./upgrade.sh or a config change
```

`./run-web.sh [config-file]` is what the service runs; use it to start the production server by hand.

### Upgrade

Pull the latest code, update dependencies (rebuilding `./env` if Python needs upgrading), and run migrations:

```bash
./upgrade.sh [config-file]
```

Migrations are committed with the code; the scripts only apply them. After changing a model, run `python manage.py makemigrations` in development and commit the new file. If `upgrade.sh` stops on untracked migration files (left by older versions that generated migrations on the host), delete the files it lists and run it again. If it says one of them changed the database schema, the tables it made already exist: when the committed migration for that change arrives, mark it applied with `python manage.py migrate <app> <migration> --fake` instead of running it.

## Configuration

`config.rc` is a shell file of `export` statements that every script sources. Pass a different file to any script to use another config (e.g. `prod.rc`).

| Variable | Description |
| --- | --- |
| `DBNAME`, `DBUSER`, `DBPASSWORD`, `DBHOST` | Postgres connection |
| `ICANN_USERNAME`, `ICANN_PASSWORD` | CZDS login |
| `ENABLED_ZONES` | Space-separated TLDs to download and search |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `REGION_NAME` | AWS credentials for S3 (region defaults to `us-east-1`) |
| `DOMAIN_BUCKET_NAME` | S3 bucket for full domain lists |
| `NEWDOMAIN_BUCKET_NAME` | S3 bucket for new-domain lists |
| `VT_APIKEY` | VirusTotal API key (optional) |
| `BASE_URL` | Public URL of this server, used for links in alerts and login emails |
| `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_FROM` | SMTP server used to send login codes (port 465 uses SSL, 587 uses STARTTLS; set `EMAIL_USE_SSL` or `EMAIL_USE_TLS` to choose for another port). With no `EMAIL_HOST`, codes are printed to the server console instead |
| `SIGNUP_REQUIRES_APPROVAL` | `true` (default): a business that signs up is not monitored until an admin approves it. `false` starts monitoring as soon as its first user signs in |
| `SIGNUP_CHECK_MX` | `true` (default) refuses new addresses at domains with no MX record |
| `SIGNUP_MAX_SEATS` | Users a self-registered client may have (5) |
| `SIGNUP_NOTIFY_EMAILS` | Extra addresses emailed when a business is waiting for approval. Superusers always are |
| `SESSION_DAYS` | How long a sign-in lasts (30) |
| `OPEN_REGISTRATION` | `true` (default) lets any email address register itself by signing in. `false` sends codes only to addresses that already have an account |
| `DJANGO_SECRET_KEY` | Signs sessions and cookies. Required with `DEBUG` off; generated by `install-web.sh` |
| `DEBUG` | `true` by default. `run-web.sh` runs with it off unless the config sets it |
| `ALLOWED_HOSTS`, `WEB_BIND`, `WEB_WORKERS`, `USE_X_FORWARDED_PROTO` | Web service settings, see [Web-only host](#web-only-host) |
| `CT_ENABLED`, `CT_MAX_ENTRIES_PER_LOG`, `CT_MAX_RUN_SECONDS`, `CT_CONTACT` | Certificate ingest, see [New certificates](#new-certificates) |

Less common settings, with defaults, are in [Watchman/settings.py](Watchman/settings.py): `MAX_NEW_AGE` (days a domain counts as new, 400), `MAX_TEMP_AGE` (days to keep files in `./tmp`, 31), `MIN_DOMAIN_LIST_LENGTH`, `DJANGO_LOG_LEVEL`, and others.

## Setting up monitoring

Start the web server and sign in to the admin at http://localhost:8000/admin/ with the email address you gave during install:

```bash
./run-server.sh [config-file]
```

### Signing in

There are no usernames or passwords. Every sign-in works the same way:

1. Enter your email address at http://localhost:8000/accounts/login/.
2. A six-digit code is emailed to you. It expires in 10 minutes and works once.
3. Enter the code. You're signed in, and your account is created if the address is new.

Without `EMAIL_HOST` configured, the code is printed in the terminal running the server. Wrong guesses, resends, and the number of codes per hour are limited; the defaults are `LOGIN_CODE_MAX_ATTEMPTS` (5 guesses per code), `LOGIN_CODE_RESEND_SECONDS` (30), `LOGIN_CODE_MAX_PER_HOUR` (5 codes per address from one IP address), `LOGIN_CODE_MAX_PER_HOUR_PER_IP` (20 per IP address), `LOGIN_CODE_MAX_PER_HOUR_PER_ADDRESS` (15 codes per address from all IP addresses together), `LOGIN_CODE_MAX_PER_DAY_PER_ADDRESS` (30), `LOGIN_CODE_MAX_FAILURES_PER_HOUR` (25 wrong codes per address, from anywhere), `LOGIN_CODE_MAX_FAILURES_PER_DAY` (75), and `LOGIN_CODE_TTL_MINUTES` (10), all overridable in the config file. A code only works in the browser that asked for it, so someone else requesting codes for your address can't cancel yours.

Deactivate accounts at http://localhost:8000/admin/accounts/customuser/. Admins can also add users there, at any address; the user then signs in with their emailed code like everyone else. Set `OPEN_REGISTRATION='false'` to make the admin the only way in.

If outgoing email is down, or wrong guesses have locked an address out, print a code on the host instead. It is 12 digits rather than 6, and works on the code form whatever limits the address has hit:

```bash
python manage.py login_code you@example.com
```

Upgrading from a version with usernames: the migration keeps every account, drops the username, and gives any user that had no email `<username>@placeholder.invalid`. Fix those addresses in the admin so their codes can reach them.

### Self-service sign-up

Anyone can sign up at the front page with their work email. Watchman then monitors the domain that address is on. What happens, and who approves what:

1. **Work email only.** A new address at a free or disposable mailbox provider (gmail.com and so on) is refused, as is a domain with no MX record. The provider list is [accounts/data/free_email_domains.txt](accounts/data/free_email_domains.txt); add **Email domain rules** in the admin to block more domains (an ISP, a university) or to allow one that's on the list.
2. **The first person from a domain** creates a client named after the domain and becomes its admin. The client starts inactive. Superusers and `SIGNUP_NOTIFY_EMAILS` are emailed.
3. **You approve the client** at http://localhost:8000/admin/Watchman/client/?approval=pending: select it and choose **Approve selected clients**, or tick **Is active** on the client. Approval creates a `brand` search for the domain and an `emailDigest` alert, and emails the user. To turn a request down, select it and choose **Turn down selected sign-ups**: that removes the client and adds a block for its domain under **Email domain rules**, so it isn't set up again on the user's next visit. Remove the rule to let the domain back in. Staff see the waiting list on their dashboard.
4. **Coworkers** who sign in later with an address at the same domain wait until the client's admin approves them on the Team page. A request the admin declines, or a member they remove, stays on that page as declined: the person is told, isn't asked about again, and can still be approved later. Being removed also ends any admin rights they had. A client set up by hand, with no admin of its own, sends these requests to you instead (**Client users** in the admin: approve or decline them with the actions there; a deleted request comes back on the person's next visit).
5. **Results** appear on the user's dashboard after the next `run_searches`, which reads every name already collected for a new search.

Users review matches on their dashboard: **False positive** dismisses one, and **This is ours** adds the match's domain to the client's own domains so nothing under it is reported again. Under Alerts each user can turn their email digest off, and the client's admin can add a Slack webhook.

Until a client is approved its users see only a waiting page. The data pages (new certificates, new-domain files, the search API) need an approved account or a staff user.

### 1. Add a client

Clients can also be set up by hand, with any searches you like.

A client is the organization you're watching for. Searches, matches, and alerts all belong to a client. Tick **Is active**: searches and alerts only run for active clients.

http://localhost:8000/admin/Watchman/client/add/

![Add a client](images/add_client.png)

### 2. Add searches

http://localhost:8000/admin/Watchman/search/add/

Each search runs against every new domain using one of four methods:

| Method | Matches when | Example criteria |
| --- | --- | --- |
| `substring` | The criteria appears anywhere in the domain (case-insensitive) | `insomniac` |
| `strdistance` | The [Levenshtein distance](https://en.wikipedia.org/wiki/Levenshtein_distance) between the domain and the criteria is less than **Tolerance** | `insomniac.tech` with tolerance `3` |
| `regex` | The regular expression matches from the start of the domain (case-insensitive) | `insomn[i1l]ac` |
| `brand` | The name imitates the client's domain: the same label under another TLD, lookalike characters, one or two edits, or the label inside a longer name. Names under the client's own domains never match. See [Watchman/brand.py](Watchman/brand.py) | `insomniac` |

A search is run once over every name already collected, then only over names that arrive later. Editing a search's criteria, method, tolerance or database in the admin starts it over; so does the **Run selected searches again** action.

A good starting point is two searches per domain: a `substring` search on the name without the TLD, and a `strdistance` search on the full domain. For `insomniac.tech` that's `insomniac` (substring) and `insomniac.tech` (strdistance), which catches both `insomniac-login.com` and `insomniak.tech`.

![Add a search](images/add_search.png)

### 3. Add an alert config

http://localhost:8000/admin/Watchman/alertconfig/add/

Pick a client and alert type, and put the type's settings in the **Settings** JSON field:

| Alert type | Settings |
| --- | --- |
| `slackWebhook` | `{"webhook": "https://hooks.slack.com/services/..."}` |
| `slack` | `{"apikey": "xoxb-...", "channel": "#alerts"}` |
| `emailDigest` | None. One email per run listing the client's new matches, sent through the site's `EMAIL_*` settings to the client's users |
| `email` | `{"server": "smtp.example.com", "sender": "watchman@example.com", "password": "...", "recipient": "you@example.com", "subject": "Watchman alert"}` (SMTP over SSL, port 465) |

A client can have several alert configs; each match is sent to all of them. `gmail` is listed in the admin but not implemented yet.

![Add an alert config](images/add_alertconfig.png)

Alerts include the matched domain, the search method, whether it has MX records and a website, and VirusTotal registrar, creation date, and reputation when `VT_APIKEY` is set.

![Email alert](images/email_alert.png)

## New certificates

Every publicly trusted TLS certificate is recorded in a [Certificate Transparency](https://certificate.transparency.dev/) (CT) log. `ingest_certs` reads the newest entries from each log on [Chrome's log list](https://www.gstatic.com/ct/log_list/v3/log_list.json) and stores each hostname it hasn't seen before in the `NewCert` table, with the issuer, serial, validity dates, and the log it came from. The approach follows [ct2shell](https://github.com/raesene/ct2shell): both log APIs are read directly (RFC 6962 `get-entries` and the tiled static-ct-api), with no third-party feed in between.

**A run reads a sample, not everything.** The logs take in about 2,500 entries a second between them, over 100 GB a day. Each run reads at most `CT_MAX_ENTRIES_PER_LOG` (10,000) of the newest entries from each log and stops after `CT_MAX_RUN_SECONDS` (900). A log resumes where the last run stopped, and when it has grown by more than the limit the older entries are skipped; the admin shows the skipped count for each log at http://localhost:8000/admin/Watchman/ctlog/. To cover more, raise the limits or run `ingest_certs` more often.

Your existing searches run against cert hostnames as well as new domains, so there is nothing to set up. Expect more matches than from domains alone: a `substring` search for `acme` also matches `acme.customer.example.net`. Set a search's **Database** to `newcerts` to match cert hostnames only. To keep searches on the default `newdomains` database away from certs, set `CT_MATCH_NEWDOMAIN_SEARCHES` to `false`; a search then needs **Database** `newcerts` or `all` to match them. Each hostname is searched once. Matches and alerts work the same as for new domains.

| Variable | Default | Description |
| --- | --- | --- |
| `CT_ENABLED` | `true` | Set to `false` to skip cert ingest |
| `CT_MAX_ENTRIES_PER_LOG` | `10000` | Newest entries read from each log per run |
| `CT_MAX_RUN_SECONDS` | `900` | Time limit for a run |
| `CT_CONTACT` | | Email or URL sent in the User-Agent. Some logs rate-limit clients that don't identify themselves |
| `CT_LOG_INCLUDE`, `CT_LOG_EXCLUDE` | | Regexes on the log name, to read only some logs |
| `CT_MAX_CERT_AGE` | `30` | Days to keep hostnames before `purge_new` deletes them |
| `CT_MATCH_NEWDOMAIN_SEARCHES` | `true` | Run `newdomains` searches against cert hostnames too |
| `CT_MAX_ENRICH_PER_RUN` | `200` | Cert matches given MX and website lookups in one `run_searches` run. Matches past the limit are saved without them and show `has_mx` and `has_website` as false |
| `NEWCERT_BUCKET_NAME` | `NEWDOMAIN_BUCKET_NAME` | S3 bucket for each run's list of new hostnames, written as `certs/YYYYMMDD-HHMMSS.txt` |

Browse the hostnames at http://localhost:8000/newcerts/.

Limits: a hostname covered only by a wildcard certificate never appears by name, and log signatures aren't verified.

## Running daily

```bash
./run-daily.sh [config-file] [--shutdown]
```

This downloads and diffs every zone in `ENABLED_ZONES`, runs searches, sends alerts for new matches, purges expired new domains, and deletes temp files older than 15 days. Run it once a day, from cron or at boot.

`--shutdown` powers the system off when the run finishes. The user running it needs permission to shut down without a password: root, a passwordless sudo rule for `shutdown`, or polkit permission to power off. If it doesn't have permission, the script exits before running.

### Run on every boot (systemd)

On systemd hosts such as Amazon Linux, install a service that runs `run-daily.sh` each time the system starts:

```bash
sudo ./install-startup.sh
```

| Option | Description |
| --- | --- |
| `--config FILE` | Config file to use (default `config.rc`) |
| `--user USER` | User to run as (default: the user who ran `sudo`; root is refused) |
| `--shutdown` | Power off after each run, and add a sudoers rule letting the user run only `shutdown -h now` without a password (checked with `visudo` before it's installed) |
| `--dry-run` | Print what would be installed without changing anything |
| `--uninstall` | Remove the service and sudoers rule |

For a once-a-day job on a cloud instance, schedule the instance to start each day and install with `--shutdown`:

```bash
sudo ./install-startup.sh --shutdown --config prod.rc
```

[docs/production-aws.md](docs/production-aws.md) documents the production setup: an EC2 instance that EventBridge Scheduler starts every morning and that stops itself after the run.

Logs:

```bash
journalctl -u watchman-daily
```

To keep the machine up for maintenance, stop the service after boot, before the run finishes:

```bash
sudo systemctl stop watchman-daily
```

## Reviewing matches

Clients review their own matches on their dashboard. All matches show up in the admin at http://localhost:8000/admin/Watchman/match/. Mark false positives with **Is fp** so they stop alerting, and **Is public** to publish a reviewed match on the public feed.

![Edit a match](images/edit_match.png)

## API

All endpoints return JSON. Most require a signed-in session.

| Endpoint | Auth | Description |
| --- | --- | --- |
| `GET /api/hits/` | User | Matches for your client (all clients for superusers). `?id=N` for one match. For staff, `&enrich=True` adds VirusTotal data. |
| `GET /api/public_hits/` | None | Reviewed, public, non-false-positive matches from the last 30 days |
| `GET /api/newdomains/` | None | New domains from the last 30 days |
| `GET /newcerts/` | User | Page of hostnames from newly logged certificates, newest first. `?q=` filters by substring, `?page=` and `?per_page=` (up to 1000) page through them, `&format=json` for JSON. |
| `GET /api/newcerts/` | User | The same list as JSON. `has_next` says whether there is another page; there is no total count |
| `GET /newdomainfiles/` | User | Page listing the latest day's new-domain list files in the `NEWDOMAIN_BUCKET_NAME` bucket, with download links. `?date=YYYY-MM-DD` for another day, `&format=json` for JSON. |
| `GET /newdomainfiles/<file>` | User | Redirects to a one-hour presigned S3 download URL for that file |
| `GET /api/isnod/?value=example.com` | User | Whether a domain is newly observed |
| `GET /api/search/?search_type=new_domain&value=foo` | User | Search new domains (`new_domain`, `domain`, or `nod`) or cert hostnames (`new_cert`) |
| `GET /api/zonestatus/` | Superuser | Status and last update time of each enabled zone |

![Hits API](images/hit.png)

## Management commands

Run these from the virtualenv (`source config.rc && source env/bin/activate`):

| Command | Description |
| --- | --- |
| `python manage.py update_zone com net ...` | Download, diff, and load new domains for the given zones |
| `python manage.py ingest_certs` | Read newly logged certificates from the CT logs. `--max-entries N`, `--run-for SECONDS`, `--logs REGEX`, `--no-upload` |
| `python manage.py run_searches` | Run active searches against new domains and new cert hostnames |
| `python manage.py run_alerts` | Send alerts for matches that haven't alerted yet |
| `python manage.py init_zones` | Load the list of zones available from CZDS |
| `python manage.py enable_zone ZONE ...` / `disable_zone ZONE` | Turn zones on or off |
| `python manage.py firstload_zonefile ZONE` | Load every domain in a zone into the `Domain` table (not part of the daily run) |
| `python manage.py diff_zone ZONE` | Diff the two most recent downloads of a zone |
| `python manage.py expire_new` / `purge_new` | Mark or delete new domains older than `MAX_NEW_AGE`. `purge_new` also deletes cert hostnames older than `CT_MAX_CERT_AGE` |
| `python manage.py clean_tmp` | Delete temp files older than `MAX_TEMP_AGE` |
