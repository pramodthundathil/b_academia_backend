from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from common.models import StoredFile
from courses import files
from courses.models import Material


@receiver(post_delete)
def remove_file(sender, instance, **kwargs) -> None:
    """Covers deleting the file itself, or anything it belongs to."""
    if issubclass(sender, (Material, StoredFile)) and instance.file_name:
        path = files.path_of(instance)
        transaction.on_commit(lambda: path.unlink(missing_ok=True))
