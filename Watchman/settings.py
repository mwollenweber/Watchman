import os
import re
from warnings import warn
from pathlib import Path
from logging.config import dictConfig
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured



def _env_bool(name, default):
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _env_list(name):
    """Space- or comma-separated list from the environment."""
    return [item for item in re.split(r"[\s,]+", os.getenv(name) or "") if item]




def _env_bool(name, default):
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


BASE_URL = os.getenv("BASE_URL") or "http://localhost:8000"
VT_APIKEY = os.getenv("VT_APIKEY") or warn("No VT API key provided")
ENABLE_WEB_SCREENSHOT = os.getenv("ENABLE_WEB_SCREENSHOT") or False
I_UNDERSTAND_THIS_IS_DANGEROUS = os.getenv("I_UNDERSTAND_THIS_IS_DANGEROUS") or False

# Celery settings
CELERY_BROKER_URL = "redis://localhost:6379/0"

# Off in production: run-web.sh turns it off unless the config sets DEBUG explicitly.
DEBUG = _env_bool("DEBUG", True)
DBNAME = os.getenv("DBNAME") or warn(
    "No Database Name set in environment variable DBNAME"
)
DBUSER = os.getenv("DBUSER") or warn(
    "No Database User set in environment variable DBUSER"
)
DBPASSWORD = os.getenv("DBPASSWORD") or warn(
    "No Database Password set in environment variable DBPASSWORD"
)
DBHOST = os.getenv("DBHOST") or warn(
    "No Database Host set in environment variable DBHOST"
)
ICANN_USERNAME = os.getenv("ICANN_USERNAME") or warn(
    "No ICANN Username set in environment variable ICANN_USERNAME"
)
ICANN_PASSWORD = os.getenv("ICANN_PASSWORD") or warn(
    "No ICANN Password set in environment variable ICANN_PASSWORD"
)
AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID") or warn(
    "No AWS Access Key ID set in environment variable"
)
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY") or warn(
    "No AWS Secret Access Key set in environment variable"
)
AWS_REGION_NAME = os.getenv("REGION_NAME") or "us-east-1"

BATCH_SIZE = os.getenv("BATCH_SIZE") or 50000
MIN_ZONE_TIME = os.getenv("MIN_ZONE_TIME") or 14400  # seconds
ZONE_UPDATE_INTERVAL = os.getenv("ZONE_UPDATE_INTERVAL") or 600.0  # seconds
MIN_UPDATE_INTERVAL = os.getenv("MIN_UPDATE_INTERVAL") or 600.0
MATCH_UPDATE_INTERVAL = os.getenv("MATCH_UPDATE_INTERVAL") or 600.0
MAX_NEW_AGE = os.getenv("MAX_NEW_AGE") or 400  # days
MAX_TEMP_AGE = os.getenv("MAX_TEMP_AGE") or 31  # days
DOMAIN_BUCKET_NAME = os.getenv("DOMAIN_BUCKET_NAME") or "domainlists"
NEWDOMAIN_BUCKET_NAME = os.getenv("NEWDOMAIN_BUCKET_NAME") or "newdomainlists"
MIN_DOMAIN_LIST_LENGTH = os.getenv("MIN_DOMAIN_LIST_LENGTH") or 10

# Certificate Transparency ingest (ingest_certs)
CT_ENABLED = (os.getenv("CT_ENABLED") or "true").lower() in ("1", "true", "yes")
CT_LOG_LIST_URL = (
    os.getenv("CT_LOG_LIST_URL")
    or "https://www.gstatic.com/ct/log_list/v3/log_list.json"
)
# Newest entries read from each log per run; anything older is skipped
CT_MAX_ENTRIES_PER_LOG = int(os.getenv("CT_MAX_ENTRIES_PER_LOG") or 10000)
CT_MAX_RUN_SECONDS = int(os.getenv("CT_MAX_RUN_SECONDS") or 900)
CT_CONCURRENCY = int(os.getenv("CT_CONCURRENCY") or 16)
# Regexes on the log name, e.g. CT_LOG_INCLUDE="Let's Encrypt|Google"
CT_LOG_INCLUDE = os.getenv("CT_LOG_INCLUDE") or ""
CT_LOG_EXCLUDE = os.getenv("CT_LOG_EXCLUDE") or ""
# Email or URL added to the User-Agent. Some logs rate-limit anonymous clients.
CT_CONTACT = os.getenv("CT_CONTACT") or ""
CT_MAX_CERT_AGE = int(os.getenv("CT_MAX_CERT_AGE") or 30)  # days
CT_INGEST_INTERVAL = float(os.getenv("CT_INGEST_INTERVAL") or 3600.0)  # seconds
# Searches whose database is "newdomains" also run against new cert names.
# Set false to limit cert matching to "newcerts" and "all" searches.
CT_MATCH_NEWDOMAIN_SEARCHES = (
    os.getenv("CT_MATCH_NEWDOMAIN_SEARCHES") or "true"
).lower() in ("1", "true", "yes")
# New cert matches given MX and website lookups in one run_searches run. The
# lookups take seconds each; matches past the limit are saved without them.
CT_MAX_ENRICH_PER_RUN = int(os.getenv("CT_MAX_ENRICH_PER_RUN") or 200)
NEWCERT_BUCKET_NAME = os.getenv("NEWCERT_BUCKET_NAME") or NEWDOMAIN_BUCKET_NAME


# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATE_DIRS = [
    f"{BASE_DIR}/templates/",
]

TEMP_DIR = f"{BASE_DIR}/tmp"

AUTH_USER_MODEL = "accounts.CustomUser"

# Sign-in: no usernames or passwords. Users enter their email address and get
# a one-time code every time. An unknown address becomes a new account when
# its first code is verified, unless OPEN_REGISTRATION is off.
LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/accounts/login/"
OPEN_REGISTRATION = _env_bool("OPEN_REGISTRATION", True)
LOGIN_CODE_TTL_MINUTES = int(os.getenv("LOGIN_CODE_TTL_MINUTES") or 10)
LOGIN_CODE_MAX_ATTEMPTS = int(os.getenv("LOGIN_CODE_MAX_ATTEMPTS") or 5)
LOGIN_CODE_RESEND_SECONDS = int(os.getenv("LOGIN_CODE_RESEND_SECONDS") or 30)
# Codes one address may be sent in an hour, counted per requesting IP address
# so requests from elsewhere can't use up its owner's allowance
LOGIN_CODE_MAX_PER_HOUR = int(os.getenv("LOGIN_CODE_MAX_PER_HOUR") or 5)
# Codes one address may be sent in an hour from every IP address together,
# so a pool of addresses can't be used to flood one mailbox
LOGIN_CODE_MAX_PER_HOUR_PER_ADDRESS = int(os.getenv("LOGIN_CODE_MAX_PER_HOUR_PER_ADDRESS") or 15)
# And in a day, so that allowance can't be used up hour after hour
LOGIN_CODE_MAX_PER_DAY_PER_ADDRESS = int(os.getenv("LOGIN_CODE_MAX_PER_DAY_PER_ADDRESS") or 30)
# Wrong codes entered for one address in an hour, from anywhere. This is what
# bounds guessing, however many networks the guesses come from.
LOGIN_CODE_MAX_FAILURES_PER_HOUR = int(os.getenv("LOGIN_CODE_MAX_FAILURES_PER_HOUR") or 25)
# And in a day, so a slow attacker can't keep the hourly limit full for weeks
LOGIN_CODE_MAX_FAILURES_PER_DAY = int(os.getenv("LOGIN_CODE_MAX_FAILURES_PER_DAY") or 75)
# Codes one IP address may request in an hour, across all email addresses
LOGIN_CODE_MAX_PER_HOUR_PER_IP = int(os.getenv("LOGIN_CODE_MAX_PER_HOUR_PER_IP") or 20)

# Sessions last this long, since every sign-in costs an email round trip
SESSION_COOKIE_AGE = int(os.getenv("SESSION_DAYS") or 30) * 86400

# Registration. A new address must be a business address: free mailbox
# providers are turned away (accounts/email_domains.py) and, with
# SIGNUP_CHECK_MX, so are domains that can't receive mail. The business's
# domain becomes a Client, which an admin must approve before it is monitored
# unless SIGNUP_REQUIRES_APPROVAL is off. Coworkers who sign up later are
# always approved by the client's own admin.
SIGNUP_REQUIRES_APPROVAL = _env_bool("SIGNUP_REQUIRES_APPROVAL", True)
SIGNUP_CHECK_MX = _env_bool("SIGNUP_CHECK_MX", True)
# Users one self-registered client may have
SIGNUP_MAX_SEATS = int(os.getenv("SIGNUP_MAX_SEATS") or 5)
# Extra addresses told about registrations awaiting approval. Superusers
# always are.
SIGNUP_NOTIFY_EMAILS = _env_list("SIGNUP_NOTIFY_EMAILS")

# Outgoing email: login codes, approval notices and match digests. Without EMAIL_HOST, codes are
# printed to the server console instead of sent.
EMAIL_HOST = os.getenv("EMAIL_HOST") or ""
EMAIL_PORT = int(os.getenv("EMAIL_PORT") or 465)
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER") or ""
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD") or ""
# The port picks SSL (465) or STARTTLS (587) unless one is set explicitly.
# Turning one on turns the other's port default off, since they can't both
# be on; turning one off leaves the other's default alone.
EMAIL_USE_SSL = _env_bool("EMAIL_USE_SSL", EMAIL_PORT == 465)
EMAIL_USE_TLS = _env_bool("EMAIL_USE_TLS", EMAIL_PORT == 587)
if EMAIL_USE_SSL and os.getenv("EMAIL_USE_SSL") and not os.getenv("EMAIL_USE_TLS"):
    EMAIL_USE_TLS = False
if EMAIL_USE_TLS and os.getenv("EMAIL_USE_TLS") and not os.getenv("EMAIL_USE_SSL"):
    EMAIL_USE_SSL = False
if EMAIL_USE_SSL and EMAIL_USE_TLS:
    raise ImproperlyConfigured("Set EMAIL_USE_SSL or EMAIL_USE_TLS, not both")
EMAIL_TIMEOUT = 20
DEFAULT_FROM_EMAIL = os.getenv("EMAIL_FROM") or EMAIL_HOST_USER or "watchman@localhost"
if EMAIL_HOST:
    EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
else:
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
    warn("No EMAIL_HOST set; login codes will be printed to the console instead of emailed")

# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/6.1/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
# The built-in key is only for development. With DEBUG off, DJANGO_SECRET_KEY
# must be set (install-web.sh generates one into the config file).
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY") or ""
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = "django-insecure-s9n)tio7xscb%r4s_1v^rptbj*bb@ycm18(_@=%#mla#u#tut2"
    else:
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY must be set when DEBUG is off. Generate one with "
            "install-web.sh or python -c 'from django.core.management.utils import "
            "get_random_secret_key as k; print(k())'"
        )


# The hosts this site answers for: the defaults, ALLOWED_HOSTS from the
# environment, and the host in BASE_URL.
_base_url = urlsplit(BASE_URL)
ALLOWED_HOSTS = [
    "localhost",
    "127.0.0.1",
    "watchman-dev.insomniac.tech",
]
for _host in _env_list("ALLOWED_HOSTS") + [_base_url.hostname or ""]:
    if _host and _host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_host)

# Origins allowed to POST (sign-in, admin). BASE_URL is always trusted.
CSRF_TRUSTED_ORIGINS = _env_list("CSRF_TRUSTED_ORIGINS")
if _base_url.scheme and _base_url.netloc:
    _origin = f"{_base_url.scheme}://{_base_url.netloc}"
    if _origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(_origin)

# Behind a load balancer or reverse proxy that terminates TLS, trust its
# X-Forwarded-Proto header so Django knows the request was HTTPS.
if _env_bool("USE_X_FORWARDED_PROTO", False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# How many proxies of yours a request passes through, for reading the client's
# address out of X-Forwarded-For (sign-in limits are counted per address).
# 1 for a load balancer alone, 2 for a CDN in front of one. Too low and
# everyone behind the outer proxy shares one allowance; too high and a client
# can choose its own address.
TRUSTED_PROXY_COUNT = int(os.getenv("TRUSTED_PROXY_COUNT") or 1)

if not DEBUG and _base_url.scheme == "https":
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

# Application definition
INSTALLED_APPS = [
    "Watchman",
    "accounts",
    "django_bootstrap5",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # WhiteNoise goes directly after SecurityMiddleware, per its docs
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "Watchman.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": TEMPLATE_DIRS,
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "Watchman.context.membership",
            ],
        },
    },
]

WSGI_APPLICATION = "Watchman.wsgi.application"


DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": DBNAME,
        "USER": DBUSER,
        "PASSWORD": DBPASSWORD,
        "HOST": DBHOST,
        "PORT": "5432",
    }
}


# Password validation
# https://docs.djangoproject.com/en/6.1/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]


# Internationalization
# https://docs.djangoproject.com/en/6.1/topics/i18n/

LANGUAGE_CODE = "en-us"

TIME_ZONE = "UTC"

USE_I18N = True

USE_TZ = True


STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
STATIC_HOST = os.environ.get("DJANGO_STATIC_HOST", "")
STATIC_URL = STATIC_HOST + "/static/"

# Default primary key field type
# https://docs.djangoproject.com/en/6.1/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
        "file": {
            "class": "logging.FileHandler",
            "filename": "general.log",
            "formatter": "verbose",
        },
        "celery": {
            "level": "DEBUG",
            "class": "logging.handlers.RotatingFileHandler",
            "filename": "celery.log",
            "formatter": "simple",
            "maxBytes": 1024 * 1024 * 100,  # 100 mb
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": os.getenv("DJANGO_LOG_LEVEL", "INFO"),
            # "level": "DEBUG",
        },
        "celery": {
            "handlers": ["console"],
            "level": os.getenv("DJANGO_LOG_LEVEL", "INFO"),
            # "level": "DEBUG",
        },
    },
    "formatters": {
        "verbose": {
            "format": "{asctime}, {levelname}, {name}, {module}, {message}",
            "style": "{",
        },
        "simple": {
            "format": "{asctime} {levelname} {message}",
            "style": "{",
        },
    },
}

dictConfig(LOGGING)
