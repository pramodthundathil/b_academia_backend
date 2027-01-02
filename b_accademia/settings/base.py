"""Settings shared by every environment. All secrets come from the environment / .env file."""

import os
from datetime import timedelta
from pathlib import Path

from celery.schedules import crontab
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent.parent
load_dotenv(BASE_DIR / ".env")


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise ImproperlyConfigured(f"Environment variable {name} is required")
    return value


def env_list(name: str, default: str = "") -> list[str]:
    return [v.strip() for v in os.environ.get(name, default).split(",") if v.strip()]


APP_VERSION = "0.1.0"
SECRET_KEY = env("SECRET_KEY")
DEBUG = False
ALLOWED_HOSTS = env_list("ALLOWED_HOSTS")
CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS")
# Address of the React app, used in invite and password emails.
WEB_URL = os.environ.get("WEB_URL", "http://localhost:5173").rstrip("/")
SITE_URL = os.environ.get("SITE_URL", "http://localhost:8000").rstrip("/")
PLATFORM_DOMAIN = os.environ.get("PLATFORM_DOMAIN", "platform.test")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "whitenoise.runserver_nostatic",
    "django.contrib.staticfiles",
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "drf_spectacular",
    "common",
    "home_auth",
    "tenants",
    "rbac",
    "notifications",
    "accounting",
    "courses",
    "enrollments",
    "progress",
    "assignments",
    "exams",
    "certificates",
    "live",
    "liveclass",
    "crm",
    "ledger",
    "hr",
    "talent",
    "api",
    "adminpanel",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "common.middleware.IdleSessionMiddleware",
    "common.middleware.RequestMetaMiddleware",
    "common.middleware.TenantContextMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "common.middleware.ContentSecurityPolicyMiddleware",
]

ROOT_URLCONF = "b_accademia.urls"
WSGI_APPLICATION = "b_accademia.wsgi.application"
ASGI_APPLICATION = "b_accademia.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("DB_NAME"),
        "USER": env("DB_USER"),
        "PASSWORD": env("DB_PASSWORD"),
        "HOST": os.environ.get("DB_HOST", "localhost"),
        "PORT": os.environ.get("DB_PORT", "5432"),
        "CONN_MAX_AGE": 60,  # reuse connections between requests
        "CONN_HEALTH_CHECKS": True,
    }
}

# Redis is used when configured; a local-memory cache keeps development dependency-free.
REDIS_URL_CACHE = os.environ.get("REDIS_URL_CACHE", "")
CACHES = {
    "default": (
        {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL_CACHE,
        }
        if REDIS_URL_CACHE
        else {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    )
}

# --- Authentication -------------------------------------------------------
AUTH_USER_MODEL = "home_auth.User"
AUTHENTICATION_BACKENDS = ["home_auth.backends.LockoutBackend"]
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]
_PV = "django.contrib.auth.password_validation."
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": _PV + "UserAttributeSimilarityValidator"},
    {"NAME": _PV + "MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": _PV + "CommonPasswordValidator"},
    {"NAME": _PV + "NumericPasswordValidator"},
]
LOGIN_URL = "adminpanel:login"
LOGIN_REDIRECT_URL = "adminpanel:dashboard"
LOGOUT_REDIRECT_URL = "adminpanel:login"
PASSWORD_RESET_TIMEOUT = 30 * 60
INVITE_MAX_AGE = timedelta(days=7)
LOGIN_LOCKOUT_WINDOW = timedelta(minutes=15)
LOGIN_MAX_FAILURES = 5  # per identifier + IP
LOGIN_MAX_FAILURES_PER_IDENTIFIER = 20  # from any IP
SESSION_COOKIE_AGE = 8 * 60 * 60
SESSION_IDLE_SECONDS = 30 * 60
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
X_FRAME_OPTIONS = "DENY"
MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"

# --- API ------------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["api.auth.AcademyJWTAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["api.permissions.HasAcademyPermission"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PAGINATION_CLASS": "api.pagination.DefaultPagination",
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "EXCEPTION_HANDLER": "api.exceptions.exception_handler",
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.UserRateThrottle",
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.ScopedRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {"user": "120/min", "anon": "120/min", "login": "20/min"},
}
SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=15),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "USER_ID_FIELD": "public_id",
    "CHECK_REVOKE_TOKEN": True,  # changing a password ends every session
}
REFRESH_COOKIE_SECURE = True
SPECTACULAR_SETTINGS = {"TITLE": "B Academia API", "VERSION": "1.0.0"}

# --- Business settings ----------------------------------------------------
TRIAL_DAYS = 30
TRIAL_REMINDER_DAYS = (7, 3, 1)
BILLING_GRACE_DAYS = 7
PLATFORM_CURRENCY = os.environ.get("PLATFORM_CURRENCY", "INR")
PANEL_PAGE_SIZE = 25

# --- Razorpay (academies pay their invoices online) -------------------------
RAZOR_KEY_ID = os.environ.get("RAZOR_KEY_ID", "")
RAZOR_KEY_SECRET = os.environ.get("RAZOR_KEY_SECRET", "")
RAZOR_BASE_URL = os.environ.get("RAZOR_BASE_URL", "").rstrip("/")
RAZOR_CHECKOUT_URL = os.environ.get("RAZOR_CHECKOUT_URL", "")
RAZOR_WEBHOOK_SECRET = os.environ.get("RAZOR_WEBHOOK_SECRET", "")

# --- Meta (leads from Facebook and Instagram ads) ----------------------------
# One app for the whole platform, from developers.facebook.com. Empty: academies cannot connect.
META_APP_ID = os.environ.get("META_APP_ID", "").strip()
META_APP_SECRET = os.environ.get("META_APP_SECRET", "").strip()
META_VERIFY_TOKEN = os.environ.get("META_VERIFY_TOKEN", "").strip()
META_VERSION = os.environ.get("META_VERSION", "v27.0").strip()

# --- Celery ---------------------------------------------------------------
CELERY_BROKER_URL = os.environ.get("REDIS_URL_BROKER", "")
CELERY_TASK_ALWAYS_EAGER = not CELERY_BROKER_URL
# Without Redis, emails go out on a background thread so pages never wait for the mail server.
BACKGROUND_THREADS = not CELERY_BROKER_URL
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_IGNORE_RESULT = True
CELERY_TASK_TIME_LIMIT = 300
CELERY_TASK_SOFT_TIME_LIMIT = 240
CELERY_TIMEZONE = "UTC"
CELERY_TASK_DEFAULT_QUEUE = "default"
CELERY_TASK_ROUTES = {
    "tenants.tasks.*": {"queue": "critical"},
    "common.tasks.*": {"queue": "notifications"},
    "home_auth.tasks.*": {"queue": "notifications"},
    "notifications.tasks.*": {"queue": "notifications"},
    "exams.tasks.*": {"queue": "notifications"},
    "live.tasks.*": {"queue": "notifications"},
    "crm.tasks.*": {"queue": "notifications"},
    "hr.tasks.*": {"queue": "notifications"},
}
CELERY_BEAT_SCHEDULE = {
    "subscription-lifecycle": {
        "task": "tenants.tasks.run_subscription_lifecycle",
        "schedule": crontab(hour=0, minute=30),
    },
    "expire-enrollments": {
        "task": "tenants.tasks.expire_enrollments",
        "schedule": crontab(hour=0, minute=40),
    },
    "exam-schedule": {
        "task": "exams.tasks.process_exam_schedule",
        "schedule": 60.0,
    },
    "live-class-reminders": {
        "task": "live.tasks.process_live_class_reminders",
        "schedule": 60.0,
    },
    "crm-whatsapp-waiting": {
        "task": "crm.tasks.deliver_waiting_whatsapp",
        "schedule": 60.0,
    },
    "crm-meta-leads": {
        "task": "crm.tasks.fetch_meta_leads",
        "schedule": 60.0,
    },
    "crm-follow-up-reminders": {
        "task": "crm.tasks.send_follow_up_reminders",
        "schedule": 60.0,
    },
    "hr-daily-reminders": {
        "task": "hr.tasks.send_daily_reminders",
        "schedule": crontab(minute=5),  # each academy has its own morning
    },
    "end-overdue-live-classes": {
        "task": "live.tasks.end_overdue_live_classes",
        "schedule": 60.0,
    },
    "clear-old-live-events": {
        "task": "live.tasks.clear_old_live_events",
        "schedule": crontab(hour=1, minute=0),
    },
}

# --- Live classes (Academia's own rooms, `realtime/`) -----------------------
# Shared with the realtime service (RT_SECRET there). Empty turns Academia rooms off.
LIVE_REALTIME_SECRET = os.environ.get("LIVE_REALTIME_SECRET", "").strip()
if LIVE_REALTIME_SECRET and len(LIVE_REALTIME_SECRET) < 32:
    raise ImproperlyConfigured("LIVE_REALTIME_SECRET must have at least 32 characters")
LIVE_REALTIME_URL = os.environ.get("LIVE_REALTIME_URL", "http://127.0.0.1:7080").rstrip("/")
# Where browsers open the room's connection when the service has an address of its own, such as
# https://realtime.example.com. Empty: the web app's own address, which passes /rt on.
LIVE_REALTIME_PUBLIC_URL = os.environ.get("LIVE_REALTIME_PUBLIC_URL", "").strip().rstrip("/")
# Rooms stay small until load tests of the media server support more.
# How long chat and other events of live classes are kept.
LIVE_EVENT_DAYS = int(os.environ.get("LIVE_EVENT_DAYS", "90"))
LIVE_MAX_PARTICIPANTS = int(os.environ.get("LIVE_MAX_PARTICIPANTS", "6"))
# A teacher may add this many minutes to a running class, this many times.
LIVE_EXTEND_MINUTES = int(os.environ.get("LIVE_EXTEND_MINUTES", "10"))
LIVE_MAX_EXTENSIONS = int(os.environ.get("LIVE_MAX_EXTENSIONS", "2"))

# --- Email ----------------------------------------------------------------
EMAIL_HOST = os.environ.get("EMAIL_HOST", "")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "true").lower() == "true"
EMAIL_USE_SSL = os.environ.get("EMAIL_USE_SSL", "false").lower() == "true"
EMAIL_TIMEOUT = 10
EMAIL_BACKEND = (
    "django.core.mail.backends.smtp.EmailBackend"
    if EMAIL_HOST
    else "django.core.mail.backends.console.EmailBackend"
)
# Without DEFAULT_FROM_EMAIL, send from the SMTP account when its username is an address.
_SENDER = EMAIL_HOST_USER if "@" in EMAIL_HOST_USER else "no-reply@platform.test"
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL") or f"B Academia <{_SENDER}>"

# --- Internationalisation (DB is always UTC; this is the panel's display zone) ---
LANGUAGE_CODE = "en-us"
TIME_ZONE = os.environ.get("DISPLAY_TIME_ZONE", "Asia/Kolkata")
USE_I18N = True
USE_TZ = True

# --- Static / media -------------------------------------------------------
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "/media/"
MEDIA_ROOT = Path(os.environ.get("MEDIA_ROOT") or BASE_DIR / "media")

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": os.environ.get("LOG_LEVEL", "INFO")},
}
