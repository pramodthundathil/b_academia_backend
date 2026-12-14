import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from api.auth import issue_tokens
from common.context import tenant_context
from courses import services as courses
from courses.models import Course, CourseTrainer, Lesson, Material, Subject, Topic
from enrollments.models import StudentPlan
from enrollments.services import enroll
from home_auth.models import User
from rbac.models import Membership, Role
from tenants.models import Academy, BillingSettings, PlatformPlan
from tenants.services import onboard_academy

PASSWORD = "Str0ng-pass-987"


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()


@pytest.fixture
def admin(db):
    return User.objects.create_superuser("boss@example.com", PASSWORD, full_name="Boss Admin")


@pytest.fixture
def panel(client, admin):
    client.force_login(admin)
    return client


@pytest.fixture
def plan(db):
    return PlatformPlan.objects.get(code="growth")


@pytest.fixture
def billing_settings(db):
    """Kerala company, 18% GST on top of prices."""
    return BillingSettings.objects.create(
        pk=1,
        legal_name="ByteBoot",
        address="Kochi",
        state="32",
        gstin="32ABCDE1234F1Z5",
        sac_code="998315",
    )


@pytest.fixture
def make_academy(admin, plan, billing_settings, django_capture_on_commit_callbacks):
    def make(n=1, **kwargs):
        with django_capture_on_commit_callbacks(execute=True):
            return onboard_academy(
                actor=admin,
                academy=Academy(name=f"Bright Minds {n}", slug=f"bright-{n}", state="32"),
                **{
                    "plan_price": plan.prices.get(months=1),
                    "trial_days": 30,
                    "admin_name": "Anita Rao",
                    "admin_email": f"anita{n}@example.com",
                    **kwargs,
                },
            )

    return make


@pytest.fixture
def academy(make_academy):
    return make_academy()


# --- API -----------------------------------------------------------------------
@pytest.fixture
def tenant():
    """Run ORM code inside one academy: `with tenant(academy): ...`"""
    return lambda academy: tenant_context(academy.pk)


@pytest.fixture
def make_member(tenant):
    def make(academy, kind="student", email=None, status="active", role=None):
        n = User.objects.count()
        user = User.objects.create_user(
            email or f"{kind}{n}@example.com", PASSWORD, full_name=f"{kind.title()} {n}"
        )
        with tenant(academy):
            role = role or Role.objects.get(base_type=kind, is_system=True)
            return Membership.objects.create(academy=academy, user=user, role=role, status=status)

    return make


@pytest.fixture
def api_for(make_member):
    """An API client signed in as a member, or as a new member of the given kind."""

    def make(academy, who="academy_admin"):
        member = make_member(academy, who) if isinstance(who, str) else who
        member = (
            Membership.objects.all_tenants()
            .select_related("user", "role", "academy")
            .get(pk=member.pk)
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(member).access_token}")
        client.member = member
        return client

    return make


@pytest.fixture
def api(api_for, academy):
    return api_for(academy)


@pytest.fixture
def make_course(tenant):
    """A published course with one free plan."""

    def make(academy, title="Violin", status="published", **plan):
        with tenant(academy):
            course = Course.objects.create(academy=academy, title=title, status=status)
            StudentPlan.objects.create(
                academy=academy, course=course, **{"name": "Free", "type": "free", **plan}
            )
            return course

    return make


# --- a course to study ------------------------------------------------------------
class World:
    """A course with one subject of two lessons, each one topic with a 100 second video."""

    def __init__(self, academy, course):
        self.academy, self.course = academy, course
        self.subject = courses.add_item(Subject, course, title="Physics")
        self.lessons, self.topics, self.videos = [], [], []
        for n in (1, 2):
            self.add_lesson(f"Lesson {n}")

    def add_lesson(self, title):
        lesson = courses.add_item(Lesson, self.subject, title=title)
        topic = courses.add_item(Topic, lesson, title=f"{title} topic")
        self.lessons.append(lesson)
        self.topics.append(topic)
        self.videos.append(self.add(topic, "recording", True, duration_seconds=100))

    def add(self, topic, kind, required, **extra):
        return Material.objects.create(
            academy=self.academy, course=self.course, topic=topic, kind=kind, title=kind,
            file_name="a.mp4" if kind == "recording" else "", ready=True, is_required=required,
            url="" if kind == "recording" else "https://example.com", **extra,
        )  # fmt: skip


@pytest.fixture
def world(academy, make_course, tenant):
    course = make_course(academy)
    with tenant(academy):
        return World(academy, course)


@pytest.fixture
def make_student(api_for, academy, make_member, world, tenant):
    def make():
        student = make_member(academy, "student")
        plan = world.course.plans.model._base_manager.get(course=world.course)
        with tenant(academy):
            e = enroll(academy, actor=student.user, student=student, course=world.course, plan=plan)
        client = api_for(academy, student)
        client.enrollment = e
        return client

    return make


@pytest.fixture
def student(make_student):
    return make_student()


@pytest.fixture
def trainer(api_for, academy, make_member, world, tenant):
    member = make_member(academy, "trainer")
    with tenant(academy):
        CourseTrainer.objects.create(academy=academy, course=world.course, trainer=member)
    return api_for(academy, member)
