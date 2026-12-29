import json
import secrets

from django.conf import settings
from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from common.context import tenant_context
from courses import services as courses
from courses.models import Course, CourseTrainer, Lesson, Subject, Topic
from enrollments.models import Enrollment, StudentPlan
from enrollments.services import enroll
from home_auth.models import User
from live import services
from rbac.models import Membership, Role
from tenants.models import Academy, BillingSettings, PlatformPlan
from tenants.services import onboard_academy

SLUG = "live-demo"
PEOPLE = {"trainer": 1, "student": 2}


class Command(BaseCommand):
    help = "Development only: people and a scheduled Academia live class to try. Safe to repeat."

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError("Only for development.")
        with transaction.atomic():
            self.stdout.write(json.dumps(self.build()))

    def build(self) -> dict:
        # New each time, so no known password is ever left in a database.
        password = secrets.token_urlsafe(12)
        academy = Academy.objects.filter(slug=SLUG).first() or self.academy()
        with tenant_context(academy.pk):
            people = {
                f"{kind}{n}": self.person(academy, kind, n, password)
                for kind, count in PEOPLE.items()
                for n in range(1, count + 1)
            }
            trainer = people["trainer1"]
            course, topic = self.course(academy, trainer)
            for key, member in people.items():
                if (
                    key.startswith("student")
                    and not Enrollment.objects.filter(student=member, course=course).exists()
                ):
                    enroll(
                        academy,
                        actor=trainer.user,
                        student=member,
                        course=course,
                        plan=course.plans.get(),
                    )
            live_class = services.schedule_live_class(
                course,
                actor=trainer.user,
                topic=topic,
                title="Demo live class",
                scheduled_at=timezone.now(),
                duration_minutes=40,
            )
        return {
            "password": password,
            **{key: member.user.email for key, member in people.items()},
            "trainer_page": f"/courses/{course.public_id}/live/{live_class.public_id}",
            "student_page": f"/learn/{course.public_id}/live/{live_class.public_id}",
        }

    def academy(self) -> Academy:
        BillingSettings.objects.get_or_create(
            pk=1, defaults={"legal_name": "Demo", "address": "Demo", "state": "32"}
        )
        owner = User.objects.create_user("owner@live-demo.test", None, full_name="Demo Owner")
        onboard_academy(
            actor=owner,
            academy=Academy(name="Live demo", slug=SLUG, state="32"),
            plan_price=PlatformPlan.objects.get(code="growth").prices.get(months=1),
            trial_days=30,
            admin_name="Demo Admin",
            admin_email="admin@live-demo.test",
        )
        return Academy.objects.get(slug=SLUG)

    def person(self, academy, kind, n, password) -> Membership:
        email = f"{kind}{n}@live-demo.test"
        user = User.objects.filter(email=email).first() or User(
            email=email, full_name=f"Demo {kind.title()} {n}"
        )
        user.set_password(password)
        user.save()
        # Tests use these people many times a minute, so each run starts with a full allowance.
        cache.delete(f"throttle_user_{user.pk}")
        role = Role.objects.get(base_type=kind, is_system=True)
        return Membership.objects.get_or_create(
            academy=academy, user=user, defaults={"role": role, "status": "active"}
        )[0]

    def course(self, academy, trainer) -> tuple[Course, Topic]:
        course, new = Course.objects.get_or_create(
            academy=academy, title="Demo course", defaults={"status": "published"}
        )
        if new:
            StudentPlan.objects.create(academy=academy, course=course, name="Free", type="free")
            CourseTrainer.objects.create(academy=academy, course=course, trainer=trainer)
            subject = courses.add_item(Subject, course, title="Demo subject")
            lesson = courses.add_item(Lesson, subject, title="Demo lesson")
            courses.add_item(Topic, lesson, title="Demo topic")
        return course, Topic.objects.filter(lesson__subject__course=course).first()
