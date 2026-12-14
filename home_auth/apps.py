from django.apps import AppConfig


class HomeAuthConfig(AppConfig):
    name = "home_auth"

    def ready(self):
        from home_auth import signals  # noqa: F401
