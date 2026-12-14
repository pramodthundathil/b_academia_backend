from django.core.management.base import BaseCommand

from courses.services import clear_unfinished_uploads
from enrollments.services import expire_enrollments
from tenants.services import run_lifecycle


class Command(BaseCommand):
    help = "Run trial reminders, trial expiry, renewals and suspensions now"

    def handle(self, *args, **options):
        # Student access first: it must run even if one academy's billing fails.
        self.stdout.write(f"{expire_enrollments()} student enrolments expired")
        clear_unfinished_uploads()
        self.stdout.write(str(run_lifecycle()))
