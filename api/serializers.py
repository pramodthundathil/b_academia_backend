from rest_framework import serializers

from common import richtext
from common.gst import STATE_NAMES
from common.models import AuditLog
from courses import files
from courses.models import Category, Course, Lesson, Material, Subject, Topic
from courses.selectors import trainer_names
from enrollments.models import Enrollment, EnrollmentLog, Payment, StudentPlan, SubjectAccess
from progress.models import MaterialProgress
from rbac.models import Membership, Role
from tenants.models import Academy, AcademyBranding, PlatformInvoice


class TenantField(serializers.SlugRelatedField):
    """A link to another record of the same academy, by public ID."""

    def __init__(self, model=None, **kwargs):
        self.model = model
        if model is not None and not kwargs.get("read_only"):
            kwargs["queryset"] = model._base_manager.none()  # replaced per request below
        super().__init__(slug_field="public_id", **kwargs)

    def get_queryset(self):
        return self.model.objects.all()

    def to_representation(self, obj):
        return str(obj.public_id)


class RichTextField(serializers.CharField):
    """Formatted text. It is cleaned here, on the way in, so what is stored is always safe."""

    def __init__(self, **kwargs):
        super().__init__(
            **{"required": False, "allow_blank": True, "max_length": richtext.MAX_LENGTH, **kwargs}
        )

    def to_internal_value(self, data) -> str:
        return richtext.clean(super().to_internal_value(data))


class IdMixin(serializers.Serializer):
    id = serializers.UUIDField(source="public_id", read_only=True)


# --- people ------------------------------------------------------------------
class MemberSerializer(IdMixin, serializers.ModelSerializer):
    full_name = serializers.CharField(source="user.full_name")
    email = serializers.EmailField(source="user.email")
    phone = serializers.CharField(source="user.phone", allow_null=True)
    role = serializers.CharField(source="role.name")
    role_id = serializers.UUIDField(source="role.public_id")

    class Meta:
        model = Membership
        fields = [
            "id", "full_name", "email", "phone", "role", "role_id", "status", "joined_at",
            "created_at",
        ]  # fmt: skip
        read_only_fields = fields

    def get_course(self, obj) -> str:
        e = obj.enrollment
        return e.course.title if e.course else e.course_title


class PersonInput(serializers.Serializer):
    full_name = serializers.CharField(max_length=150)
    email = serializers.EmailField()
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)


class NewPersonInput(PersonInput):
    role = TenantField(Role, required=False)


class AssignRoleInput(serializers.Serializer):
    role = TenantField(Role)


class EditPersonInput(serializers.Serializer):
    full_name = serializers.CharField(max_length=150)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True, allow_null=True)


class RoleSerializer(IdMixin, serializers.ModelSerializer):
    permissions = serializers.SlugRelatedField("codename", many=True, read_only=True)
    people = serializers.IntegerField(read_only=True)

    class Meta:
        model = Role
        fields = ["id", "name", "base_type", "is_system", "permissions", "people"]
        read_only_fields = fields

    def get_course(self, obj) -> str:
        e = obj.enrollment
        return e.course.title if e.course else e.course_title


class RoleInput(serializers.Serializer):
    name = serializers.CharField(max_length=80)
    permissions = serializers.ListField(child=serializers.CharField(max_length=64), max_length=200)


# --- academy -----------------------------------------------------------------
class AcademySerializer(IdMixin, serializers.ModelSerializer):
    razorpay_key_secret = serializers.CharField(
        max_length=200, required=False, allow_blank=True, write_only=True
    )
    razorpay_webhook_secret = serializers.CharField(
        max_length=200, required=False, allow_blank=True, write_only=True
    )
    razorpay_configured = serializers.SerializerMethodField()

    class Meta:
        model = Academy
        fields = [
            "id", "name", "slug", "status", "country", "timezone", "currency", "legal_name",
            "gstin", "billing_address", "state", "razorpay_key_id", "razorpay_key_secret",
            "razorpay_webhook_secret", "razorpay_configured",
        ]  # fmt: skip
        read_only_fields = ["slug", "status", "currency", "country"]

    def get_razorpay_configured(self, obj) -> bool:
        return obj.is_razorpay_ready

    def _clean_secret(self, value: str) -> str:
        return value.strip().strip("\"'").strip()

    def validate_razorpay_key_id(self, value: str) -> str:
        return self._clean_secret(value)

    def validate_razorpay_key_secret(self, value: str) -> str:
        return self._clean_secret(value)

    def validate_razorpay_webhook_secret(self, value: str) -> str:
        return self._clean_secret(value)

    def validate(self, data):
        get = lambda key: data.get(key, getattr(self.instance, key))  # noqa: E731
        gstin, state = get("gstin"), get("state")
        if get("country").strip().lower() == "india" and not state:
            raise serializers.ValidationError({"state": ["Choose a state. GST depends on it."]})
        if gstin and state and gstin[:2] != state:
            raise serializers.ValidationError(
                {"gstin": [f"This GSTIN is not from {STATE_NAMES[state]}."]}
            )
        return data


class BrandingSerializer(serializers.ModelSerializer):
    class Meta:
        model = AcademyBranding
        fields = ["logo", "primary_color", "secondary_color", "support_email", "support_phone"]
        read_only_fields = ["logo"]


class PaymentProofInput(serializers.Serializer):
    payment_id = serializers.CharField(max_length=40)
    signature = serializers.CharField(max_length=128)


class InvoiceSerializer(IdMixin, serializers.ModelSerializer):
    plan = serializers.CharField(source="plan.name")
    total = serializers.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        model = PlatformInvoice
        fields = [
            "id", "number", "plan", "period_label", "status", "currency", "list_price",
            "discount_name", "discount_amount", "amount", "cgst", "sgst", "igst", "tax", "total",
            "gst_rate", "issued_at", "due_at", "paid_at", "period_start", "period_end",
        ]  # fmt: skip
        read_only_fields = fields

    def get_course(self, obj) -> str:
        e = obj.enrollment
        return e.course.title if e.course else e.course_title


# --- courses -------------------------------------------------------------------
class CategorySerializer(IdMixin, serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ["id", "name"]


def course_image_link(course: Course | None, membership) -> str:
    """Empty when the course has no picture. Lists need the course's `image` selected."""
    image = getattr(course, "image", None)
    return files.link_for(image, membership, steady=True) if image else ""


class CourseSerializer(IdMixin, serializers.ModelSerializer):
    """Needs `membership` in the context: the link to the picture is signed for that person."""

    category = TenantField(Category, required=False, allow_null=True)
    category_name = serializers.CharField(source="category.name", read_only=True, default="")
    students = serializers.IntegerField(read_only=True, default=0)
    image = serializers.SerializerMethodField()

    class Meta:
        model = Course
        fields = [
            "id", "title", "description", "category", "category_name", "level", "language",
            "status", "access_months", "pass_percentage", "certificate_enabled", "students",
            "created_at", "image",
        ]  # fmt: skip
        read_only_fields = ["status", "created_at"]

    def get_image(self, obj) -> str:
        return course_image_link(obj, self.context["membership"])


class CourseRow(CourseSerializer):
    """For lists, with who teaches it."""

    trainer_names = serializers.SerializerMethodField()

    class Meta(CourseSerializer.Meta):
        fields = [*CourseSerializer.Meta.fields, "trainer_names"]

    def get_trainer_names(self, obj) -> list[str]:
        return trainer_names(obj)


class TopicSerializer(IdMixin, serializers.ModelSerializer):
    lesson = TenantField(Lesson, write_only=True)
    description = RichTextField()
    recordings = serializers.IntegerField(read_only=True, default=0)
    references = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Topic
        fields = [
            "id", "lesson", "title", "description", "is_published", "is_required",
            "duration_minutes", "recordings", "references",
        ]  # fmt: skip


class LessonSerializer(IdMixin, serializers.ModelSerializer):
    subject = TenantField(Subject, write_only=True)
    description = RichTextField()
    topics = TopicSerializer(many=True, read_only=True)

    class Meta:
        model = Lesson
        fields = ["id", "subject", "title", "description", "is_published", "topics"]


class SubjectSerializer(IdMixin, serializers.ModelSerializer):
    course = TenantField(Course, write_only=True)
    description = RichTextField()
    lessons = LessonSerializer(many=True, read_only=True)

    class Meta:
        model = Subject
        fields = [
            "id", "course", "title", "description", "is_published", "is_sequential", "lessons",
        ]  # fmt: skip


class SubjectRowSerializer(IdMixin, serializers.ModelSerializer):
    course = serializers.CharField(source="course.title")
    course_id = serializers.UUIDField(source="course.public_id")

    class Meta:
        model = Subject
        fields = ["id", "title", "course", "course_id"]
        read_only_fields = fields


class LessonRowSerializer(IdMixin, serializers.ModelSerializer):
    subject = serializers.CharField(source="subject.title")

    class Meta:
        model = Lesson
        fields = ["id", "title", "subject"]
        read_only_fields = fields


class TopicRowSerializer(IdMixin, serializers.ModelSerializer):
    lesson = serializers.CharField(source="lesson.title")
    subject = serializers.CharField(source="lesson.subject.title")

    class Meta:
        model = Topic
        fields = ["id", "title", "lesson", "subject"]
        read_only_fields = fields


class MaterialSerializer(IdMixin, serializers.ModelSerializer):
    """Needs `membership` in the context: links are signed for that person."""

    topic_id = serializers.UUIDField(source="topic.public_id", default=None)
    topic = serializers.CharField(source="topic.title", default="")
    related_video = serializers.UUIDField(source="related_video.public_id", default=None)
    by = serializers.CharField(source="uploaded_by.full_name", default="")
    view = serializers.SerializerMethodField()
    link = serializers.SerializerMethodField()
    mine = serializers.SerializerMethodField()
    cover = serializers.SerializerMethodField()

    class Meta:
        model = Material
        fields = [
            "id", "kind", "title", "description", "is_required", "related_video", "topic",
            "topic_id", "file_name", "size", "duration_seconds", "view", "link", "mine", "by",
            "created_at", "status", "page_count", "cover",
        ]  # fmt: skip
        read_only_fields = fields

    def get_course(self, obj) -> str:
        e = obj.enrollment
        return e.course.title if e.course else e.course_title

    def get_view(self, obj) -> str:
        return files.viewer(obj.file_name)

    def get_link(self, obj) -> str:
        return obj.url or files.link_for(obj, self.context["membership"])

    def get_mine(self, obj) -> bool:
        return obj.uploaded_by_id == self.context["membership"].user_id

    def get_cover(self, obj) -> str:
        cover = getattr(obj, "cover", None) if self.get_view(obj) == "pdf" else None
        return files.link_for(cover, self.context["membership"]) if cover else ""


class LibraryMaterialSerializer(MaterialSerializer):
    """The same in a list across courses."""

    course = serializers.CharField(source="course.title")
    course_id = serializers.UUIDField(source="course.public_id")
    subject = serializers.CharField(source="topic.lesson.subject.title", default="")
    subject_id = serializers.UUIDField(source="topic.lesson.subject.public_id", default=None)

    class Meta(MaterialSerializer.Meta):
        fields = [
            *MaterialSerializer.Meta.fields, "course", "course_id", "subject", "subject_id",
        ]  # fmt: skip
        read_only_fields = fields


class MaterialInput(serializers.Serializer):
    course = TenantField(Course)
    topic = TenantField(Topic, required=False, allow_null=True)
    kind = serializers.ChoiceField(Material.Kind.choices)
    title = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    url = serializers.URLField(max_length=1000, required=False, allow_blank=True, default="")
    file_name = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    size = serializers.IntegerField(min_value=1, required=False)
    duration_seconds = serializers.IntegerField(min_value=0, max_value=86400, default=0)
    description = serializers.CharField(
        max_length=5000, required=False, allow_blank=True, default=""
    )
    status = serializers.ChoiceField(Material.Status.choices, default=Material.Status.PUBLISHED)

    def validate(self, data):
        if data["kind"] == Material.Kind.LINK:
            if not data["url"].startswith(("http://", "https://")):
                raise serializers.ValidationError({"url": ["Enter a web address."]})
            data["title"] = data["title"] or data["url"][:200]
        elif not (data["file_name"] and data.get("size")):
            raise serializers.ValidationError({"file_name": ["Choose a file."]})
        return data


class MaterialEdit(serializers.ModelSerializer):
    related_video = TenantField(Material, required=False, allow_null=True)

    class Meta:
        model = Material
        fields = ["title", "description", "is_required", "related_video", "status"]


class ReplaceInput(serializers.Serializer):
    file_name = serializers.CharField(max_length=200)
    size = serializers.IntegerField(min_value=1)


class WatchInput(serializers.Serializer):
    """What a student watched since the last report, as [from, to] seconds."""

    ranges = serializers.ListField(
        child=serializers.ListField(
            child=serializers.FloatField(min_value=0, max_value=86400), min_length=2, max_length=2
        ),
        max_length=50,
    )
    position = serializers.FloatField(min_value=0, max_value=86400)
    duration = serializers.FloatField(min_value=1, max_value=86400)


class ReadingInput(serializers.Serializer):
    seconds = serializers.IntegerField(min_value=0, max_value=60, default=0)
    bookmarked = serializers.BooleanField(required=False)
    complete = serializers.BooleanField(required=False, default=False)
    page = serializers.IntegerField(min_value=1, max_value=100_000, required=False)


class StudentPlanSerializer(IdMixin, serializers.ModelSerializer):
    course = TenantField(Course)
    subject = TenantField(Subject, required=False, allow_null=True)
    subject_title = serializers.CharField(source="subject.title", read_only=True, default="")
    type_label = serializers.CharField(source="get_type_display", read_only=True)

    class Meta:
        model = StudentPlan
        fields = [
            "id", "course", "subject", "subject_title", "name", "type", "type_label", "price",
            "grace_days", "is_active",
        ]  # fmt: skip

    def validate(self, data):
        if self.instance:
            data.pop("course", None)
        course = data.get("course") or getattr(self.instance, "course", None)
        subject = data.get("subject", getattr(self.instance, "subject", None))
        if subject and course and subject.course_id != course.pk:
            raise serializers.ValidationError({"subject": ["Choose a subject of this course."]})
        kind = data.get("type", getattr(self.instance, "type", None))
        price = data.get("price", getattr(self.instance, "price", 0))
        if kind == StudentPlan.Type.FREE:
            data["price"] = 0
        elif not price:
            raise serializers.ValidationError({"price": ["Enter a price, or make the plan free."]})
        return data


# --- enrolments ------------------------------------------------------------------
class SubjectAccessSerializer(IdMixin, serializers.ModelSerializer):
    subject_id = serializers.UUIDField(source="subject.public_id")
    subject = serializers.CharField(source="subject.title")
    plan_id = serializers.UUIDField(source="plan.public_id")
    plan = serializers.CharField(source="plan.name")

    class Meta:
        model = SubjectAccess
        fields = [
            "id", "subject_id", "subject", "plan_id", "plan", "amount", "payment_status",
            "has_access", "subscription_valid_until", "granted_at",
        ]  # fmt: skip
        read_only_fields = fields

    def get_course(self, obj) -> str:
        e = obj.enrollment
        return e.course.title if e.course else e.course_title


class EnrollmentSerializer(IdMixin, serializers.ModelSerializer):
    student = serializers.CharField(source="student.user.full_name")
    student_id = serializers.UUIDField(source="student.public_id")
    student_email = serializers.CharField(source="student.user.email")
    course = serializers.SerializerMethodField()
    course_id = serializers.SerializerMethodField()
    course_deleted = serializers.SerializerMethodField()
    course_status = serializers.SerializerMethodField()
    plan = serializers.SerializerMethodField()
    plan_price = serializers.SerializerMethodField()
    currency = serializers.CharField(source="academy.currency")
    recurring = serializers.SerializerMethodField()
    subject_accesses = SubjectAccessSerializer(many=True, read_only=True)

    class Meta:
        model = Enrollment
        fields = [
            "id", "student", "student_id", "student_email", "course", "course_id", "course_deleted",
            "course_status", "plan", "plan_price", "currency", "recurring", "status",
            "access_scope", "payment_status", "has_access", "starts_at", "access_expires_at",
            "subscription_valid_until", "subject_accesses", "created_at",
        ]  # fmt: skip
        read_only_fields = fields

    def get_course(self, obj) -> str:
        e = obj.enrollment
        return e.course.title if e.course else e.course_title

    def get_course(self, obj) -> str:
        return obj.course.title if obj.course else obj.course_title

    def get_course_id(self, obj):
        return str(obj.course.public_id) if obj.course else None

    def get_course_deleted(self, obj) -> bool:
        return obj.course is None

    def get_course_status(self, obj) -> str | None:
        return obj.course.status if obj.course else None

    def get_plan(self, obj) -> str:
        return obj.plan.name if obj.plan else obj.plan_name

    def get_plan_price(self, obj):
        return obj.plan.price if obj.plan else None

    def get_recurring(self, obj) -> bool:
        return obj.plan.months is not None if obj.plan else False


class EnrollmentRow(EnrollmentSerializer):
    """For the academy's list, with who teaches the course."""

    trainer_names = serializers.SerializerMethodField()

    class Meta(EnrollmentSerializer.Meta):
        fields = [*EnrollmentSerializer.Meta.fields, "trainer_names"]
        read_only_fields = fields

    def get_trainer_names(self, obj) -> list[str]:
        return trainer_names(obj.course)


class EnrollmentLogSerializer(IdMixin, serializers.ModelSerializer):
    by = serializers.CharField(source="by_user.full_name", default="")

    class Meta:
        model = EnrollmentLog
        fields = ["id", "action", "reason", "old_value", "new_value", "by", "created_at"]
        read_only_fields = fields

    def get_course(self, obj) -> str:
        e = obj.enrollment
        return e.course.title if e.course else e.course_title


class PaymentInput(serializers.Serializer):
    method = serializers.ChoiceField(
        [(m.value, m.label) for m in Payment.MANUAL_METHODS], required=False, allow_blank=True
    )
    reference = serializers.CharField(max_length=120, required=False, allow_blank=True)
    reason = serializers.CharField(max_length=300, required=False, allow_blank=True)


class EnrollInput(PaymentInput):
    student = TenantField(Membership)
    course = TenantField(Course)
    plan = TenantField(StudentPlan)
    subject = TenantField(Subject, required=False, allow_null=True)
    subjects = TenantField(Subject, many=True, required=False)
    payment_mode = serializers.ChoiceField(
        ["razorpay", "manual", "without_payment"], required=False, allow_blank=True
    )


class RecordPaymentInput(PaymentInput):
    subject_access = TenantField(SubjectAccess, required=False, allow_null=True)
    subject = TenantField(Subject, required=False, allow_null=True)


class GrantAccessInput(serializers.Serializer):
    subject_access = TenantField(SubjectAccess, required=False, allow_null=True)
    subject = TenantField(Subject, required=False, allow_null=True)
    reason = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")


class RenewInput(PaymentInput):
    subject_access = TenantField(SubjectAccess, required=False, allow_null=True)
    subject = TenantField(Subject, required=False, allow_null=True)


class StudentPayInput(serializers.Serializer):
    subject_access = TenantField(SubjectAccess, required=False, allow_null=True)
    subject = TenantField(Subject, required=False, allow_null=True)


class StudentConfirmInput(PaymentProofInput):
    subject_access = TenantField(SubjectAccess, required=False, allow_null=True)
    subject = TenantField(Subject, required=False, allow_null=True)


class ReasonInput(serializers.Serializer):
    reason = serializers.CharField(max_length=300)


class ExtendInput(ReasonInput):
    days = serializers.IntegerField(min_value=1, max_value=3650)


class PaymentSerializer(IdMixin, serializers.ModelSerializer):
    student = serializers.CharField(source="enrollment.student.user.full_name")
    course = serializers.SerializerMethodField()
    subject = serializers.CharField(source="subject_access.subject.title", default="")
    subject_id = serializers.UUIDField(source="subject_access.subject.public_id", default=None)
    enrollment_id = serializers.UUIDField(source="enrollment.public_id")
    method_label = serializers.CharField(source="get_method_display")
    recorded_by = serializers.CharField(source="recorded_by.full_name", default="")

    class Meta:
        model = Payment
        fields = [
            "id", "student", "course", "subject", "subject_id", "enrollment_id", "amount",
            "currency", "method_label", "reference", "paid_at", "recorded_by",
        ]  # fmt: skip
        read_only_fields = fields

    def get_course(self, obj) -> str:
        e = obj.enrollment
        return e.course.title if e.course else e.course_title


class MyPaymentSerializer(PaymentSerializer):
    """A student's own payment, without the names of staff."""

    student = enrollment_id = recorded_by = None

    class Meta(PaymentSerializer.Meta):
        fields = ["id", "course", "amount", "currency", "method_label", "reference", "paid_at"]
        read_only_fields = fields

    def get_course(self, obj) -> str:
        e = obj.enrollment
        return e.course.title if e.course else e.course_title


class ProgressSerializer(IdMixin, serializers.ModelSerializer):
    """One video or file a student opened."""

    title = serializers.CharField(source="material.title")
    kind = serializers.CharField(source="material.kind")
    topic = serializers.CharField(source="material.topic.title", default="")
    topic_id = serializers.UUIDField(source="material.topic.public_id", default=None)
    lesson = serializers.CharField(source="material.topic.lesson.title", default="")
    subject = serializers.CharField(source="material.topic.lesson.subject.title", default="")

    class Meta:
        model = MaterialProgress
        fields = [
            "id", "title", "kind", "topic", "topic_id", "lesson", "subject", "percent", "position",
            "watched_seconds", "flagged", "last_seen_at", "completed_at",
        ]  # fmt: skip
        read_only_fields = fields

    def get_course(self, obj) -> str:
        e = obj.enrollment
        return e.course.title if e.course else e.course_title


class AuditSerializer(IdMixin, serializers.ModelSerializer):
    """One thing someone did. Needs `labels` in the context, from `audit_labels`."""

    what = serializers.SerializerMethodField()
    changes = serializers.SerializerMethodField()

    class Meta:
        model = AuditLog
        fields = ["id", "action", "what", "changes", "reason", "ip", "created_at"]
        read_only_fields = fields

    def get_what(self, obj) -> str:
        # Work that was deleted since has no name any more, only numbers that mean nothing.
        unnamed = {
            "assignments.submission": "Deleted work",
            "exams.attempt": "Deleted exam sitting",
        }
        found = self.context["labels"].get(obj.object_id)
        return found or unnamed.get(obj.object_type, obj.object_label)

    def get_changes(self, obj) -> list[dict]:
        return [{"field": k, "old": old, "new": new} for k, old, new in obj.changes]


class ActivitySerializer(ProgressSerializer):
    """The same, in a list over several courses."""

    course = serializers.CharField(source="material.course.title")

    class Meta(ProgressSerializer.Meta):
        fields = [*ProgressSerializer.Meta.fields, "course"]
        read_only_fields = fields


class StudentProgressSerializer(IdMixin, serializers.ModelSerializer):
    """One row of the trainer's progress table; `id` is the enrolment."""

    student = serializers.CharField(source="student.user.full_name")
    student_email = serializers.CharField(source="student.user.email")
    done = serializers.IntegerField()
    last_active = serializers.DateTimeField()

    class Meta:
        model = Enrollment
        fields = ["id", "student", "student_email", "done", "last_active", "access_expires_at"]
        read_only_fields = fields

    def get_course(self, obj) -> str:
        e = obj.enrollment
        return e.course.title if e.course else e.course_title
