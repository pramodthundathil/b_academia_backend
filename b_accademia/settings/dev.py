from .base import *  # noqa: F403

DEBUG = True
REFRESH_COOKIE_SECURE = False  # plain http on localhost
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]", *ALLOWED_HOSTS]  # noqa: F405
