from django.apps import AppConfig
from django.db.models.signals import post_migrate


def _sync(sender, using, **kwargs):
    from django.db import connections

    # A partial migrate can run before the table exists.
    if "rbac_permission" not in connections[using].introspection.table_names():
        return
    from rbac.services import sync_permissions

    sync_permissions()


class RbacConfig(AppConfig):
    name = "rbac"

    def ready(self):
        post_migrate.connect(_sync, sender=self)
