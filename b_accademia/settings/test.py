from .base import *  # noqa: F403

ALLOWED_HOSTS = ["testserver"]
SITE_URL = WEB_URL = "http://testserver"
BACKGROUND_THREADS = False
MEDIA_ROOT = "/nonexistent"  # tests that write files use the media_files fixture
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
CELERY_BROKER_URL = ""
CELERY_TASK_ALWAYS_EAGER = True
# Never the real keys.
RAZOR_KEY_ID, RAZOR_KEY_SECRET, RAZOR_WEBHOOK_SECRET = "test_key", "test_secret", "hook_secret"
RAZOR_BASE_URL = "https://razorpay.invalid/v1"
RAZOR_CHECKOUT_URL = "https://razorpay.invalid/checkout.js"
META_APP_ID, META_APP_SECRET, META_VERIFY_TOKEN = "app1", "meta_secret", "verify_me"
LIVE_REALTIME_SECRET = "test-only-secret-for-live-rooms-0123456789"
LIVE_REALTIME_URL = "http://realtime.invalid"
