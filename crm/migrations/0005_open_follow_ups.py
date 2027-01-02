"""Follow-ups that are open now get a record. Every change to one left an entry in the history, so
the latest call or follow-up entry is the one that planned it. Older ones left no due date."""

from django.db import migrations
from django.db.models import OuterRef, Subquery


def forwards(apps, schema_editor):
    Activity = apps.get_model("crm", "Activity")
    FollowUp = apps.get_model("crm", "FollowUp")
    Lead = apps.get_model("crm", "Lead")
    planned_in = (
        Activity._base_manager.filter(lead=OuterRef("pk"), kind__in=["call", "follow_up"])
        .order_by("-created_at", "-id")
        .values("pk")[:1]
    )
    leads = (
        Lead._base_manager.filter(next_follow_up_at__isnull=False, follow_ups=None)
        .annotate(entry=Subquery(planned_in))
        .values_list("pk", "academy_id", "next_follow_up_at", "follow_up_has_time", "entry")
    )
    FollowUp._base_manager.bulk_create(
        (
            FollowUp(
                lead_id=pk, academy_id=academy, due_at=due, has_time=timed, planned_in_id=entry
            )
            for pk, academy, due, timed, entry in leads.iterator()
        ),
        batch_size=1000,
    )


class Migration(migrations.Migration):
    dependencies = [("crm", "0004_follow_ups")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
