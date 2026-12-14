from django.core.management.base import BaseCommand

from rbac.services import sync_permissions


class Command(BaseCommand):
    help = "Sync the permission catalog to the database"

    def handle(self, *args, **options):
        self.stdout.write(f"{sync_permissions()} permissions in sync")
