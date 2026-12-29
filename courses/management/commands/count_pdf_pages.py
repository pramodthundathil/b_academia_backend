from django.core.management.base import BaseCommand

from common.exceptions import BusinessError
from courses import files
from courses.models import Material


class Command(BaseCommand):
    help = "Fills in the page count of PDFs uploaded before it was recorded. Safe to repeat."

    def handle(self, *args, **options):
        found = Material.objects.all_tenants().filter(
            ready=True, page_count=0, file_name__iendswith=".pdf"
        )
        done = 0
        for m in found.select_related("academy").iterator():
            try:
                pages = files.pdf_pages(files.path_of(m), m.file_name)
            except (BusinessError, OSError) as error:
                self.stderr.write(f"{m.public_id}: {error}")
                continue
            Material.objects.all_tenants().filter(pk=m.pk).update(page_count=pages)
            done += 1
        self.stdout.write(f"{done} counted")
