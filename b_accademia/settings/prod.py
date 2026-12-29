"""Production. Fails at start-up when a required variable is missing."""

from .base import *  # noqa: F403
from .base import MIDDLEWARE, REST_FRAMEWORK, env

ALLOWED_HOSTS = [h.strip() for h in env("ALLOWED_HOSTS").split(",") if h.strip()]
SITE_URL = env("SITE_URL").rstrip("/")
WEB_URL = env("WEB_URL").rstrip("/")
# Without Redis, background work would run inside requests, so it is mandatory here.
CELERY_BROKER_URL = env("REDIS_URL_BROKER")
CELERY_TASK_ALWAYS_EAGER = False
BACKGROUND_THREADS = False
REDIS_URL_CACHE = env("REDIS_URL_CACHE")
EMAIL_HOST = env("EMAIL_HOST")
RAZOR_KEY_ID = env("RAZOR_KEY_ID")
RAZOR_KEY_SECRET = env("RAZOR_KEY_SECRET")
RAZOR_BASE_URL = env("RAZOR_BASE_URL").rstrip("/")
RAZOR_CHECKOUT_URL = env("RAZOR_CHECKOUT_URL")
RAZOR_WEBHOOK_SECRET = env("RAZOR_WEBHOOK_SECRET")
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"

# One proxy (Nginx) stands in front, and nothing else can reach gunicorn from outside, so the
# visitor's address is the last one in X-Forwarded-For.
MIDDLEWARE = ["common.middleware.VisitorAddressMiddleware", *MIDDLEWARE]
REST_FRAMEWORK = {**REST_FRAMEWORK, "NUM_PROXIES": 1}

SECURE_SSL_REDIRECT = True
SECURE_REDIRECT_EXEMPT = [r"^api/v1/internal/"]  # signed calls that never leave this server
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SESSION_ENGINE = "django.contrib.sessions.backends.cached_db"

# Hashed, compressed static files that browsers can cache for a year.
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
