from rest_framework import serializers

from api.serializers import IdMixin, MaterialSerializer, RichTextField, TenantField
from courses.models import Course, Lesson, Material, Topic
from enrollments.models import Enrollment
from live import native, selectors
from live.models import LiveAttendance, LiveClass
from liveclass.models import (
    AttendanceSession,
    ClassRecording,
    LiveClassEvent,
    LiveClassParticipant,
)
from notifications.models import Notification


class LiveClassInput(serializers.Serializer):
    course = TenantField(Course, required=False, allow_null=True)
    lesson = TenantField(Lesson, required=False, allow_null=True)
    topic = TenantField(Topic, required=False, allow_null=True)
    title = serializers.CharField(max_length=150)
    description = RichTextField()
    scheduled_at = serializers.DateTimeField()
    duration_minutes = serializers.IntegerField(min_value=1, max_value=600, default=40)
    max_participants = serializers.IntegerField(min_value=2, max_value=101, default=101)
    recording_enabled = serializers.BooleanField(default=True)

    def validate(self, data):
        topic = data.get("topic")
        lesson = data.get("lesson")
        course = data.get("course")
        if topic is not None:
            if lesson is not None and topic.lesson_id != lesson.pk:
                raise serializers.ValidationError(
                    {"topic": ["Choose a topic from the selected lesson."]}
                )
            lesson = topic.lesson
            data["lesson"] = lesson
        if lesson is None:
            raise serializers.ValidationError(
                {"lesson": ["Choose a lesson or topic for this live class."]}
            )
        lesson_course = lesson.subject.course
        if course is not None and course.pk != lesson_course.pk:
            raise serializers.ValidationError(
                {"lesson": ["Choose a lesson from the selected course."]}
            )
        data["course"] = lesson_course
        return data


class LiveClassEdit(serializers.Serializer):
    lesson = TenantField(Lesson, required=False)
    topic = TenantField(Topic, required=False, allow_null=True)
    title = serializers.CharField(max_length=150, required=False)
    description = RichTextField()
    scheduled_at = serializers.DateTimeField(required=False)
    duration_minutes = serializers.IntegerField(min_value=1, max_value=600, required=False)
    max_participants = serializers.IntegerField(min_value=2, max_value=101, required=False)
    recording_enabled = serializers.BooleanField(required=False)


class LiveRecordingInput(serializers.Serializer):
    title = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    file_name = serializers.CharField(max_length=200)
    size = serializers.IntegerField(min_value=1)
    duration_seconds = serializers.IntegerField(min_value=0, max_value=86400, default=0)


class LiveClassSerializer(IdMixin, serializers.ModelSerializer):
    course = serializers.UUIDField(source="course.public_id", read_only=True)
    course_title = serializers.CharField(source="course.title", read_only=True)
    subject = serializers.UUIDField(source="lesson.subject.public_id", read_only=True)
    subject_title = serializers.CharField(source="lesson.subject.title", read_only=True)
    lesson = serializers.UUIDField(source="lesson.public_id", read_only=True)
    lesson_title = serializers.CharField(source="lesson.title", read_only=True)
    topic = serializers.UUIDField(source="topic.public_id", default=None, read_only=True)
    topic_title = serializers.CharField(source="topic.title", default="", read_only=True)
    host_name = serializers.CharField(source="host.full_name", default="", read_only=True)
    attended_count = serializers.IntegerField(read_only=True, default=0)
    present_count = serializers.IntegerField(read_only=True, default=0)
    room_limit = serializers.SerializerMethodField()
    recording = serializers.SerializerMethodField()

    class Meta:
        model = LiveClass
        fields = [
            "id",
            "course",
            "course_title",
            "subject",
            "subject_title",
            "lesson",
            "lesson_title",
            "topic",
            "topic_title",
            "title",
            "description",
            "scheduled_at",
            "duration_minutes",
            "status",
            "host_name",
            "max_participants",
            "room_limit",
            "recording_enabled",
            "room_name",
            "started_at",
            "ended_at",
            "cancelled_at",
            "attended_count",
            "present_count",
            "recording",
            "created_at",
        ]
        read_only_fields = fields

    def get_room_limit(self, obj) -> int:
        return native.room_limit(obj)

    def get_recording(self, obj):
        if not obj.recording or not obj.recording.ready:
            return None
        return MaterialSerializer(obj.recording, context=self.context).data


class ParticipantSerializer(IdMixin, serializers.ModelSerializer):
    member = serializers.UUIDField(source="membership.public_id", read_only=True)
    name = serializers.CharField(source="membership.user.full_name", read_only=True)
    first_seen_at = serializers.DateTimeField(source="created_at", read_only=True)
    removed_by = serializers.CharField(source="removed_by.full_name", default="", read_only=True)

    class Meta:
        model = LiveClassParticipant
        fields = ["id", "member", "name", "role", "first_seen_at", "removed_at", "removed_by"]
        read_only_fields = fields


class _StudentRow(IdMixin, serializers.ModelSerializer):
    """A student of a course. `id` is the enrolment."""

    student_id = serializers.UUIDField(source="student.public_id", read_only=True)
    student = serializers.CharField(source="student.user.full_name", read_only=True)
    student_email = serializers.CharField(source="student.user.email", read_only=True)
    duration_seconds = serializers.IntegerField(source="seconds", read_only=True)


class AttendanceSerializer(_StudentRow):
    enrollment_id = serializers.UUIDField(source="public_id", read_only=True)
    status = serializers.CharField(source="result", read_only=True)
    joined_at = serializers.DateTimeField(read_only=True)
    left_at = serializers.DateTimeField(read_only=True)
    stays = serializers.IntegerField(read_only=True)

    class Meta:
        model = Enrollment
        fields = [
            "id", "enrollment_id", "student_id", "student", "student_email", "status",
            "joined_at", "left_at", "duration_seconds", "stays",
        ]  # fmt: skip


class StaySerializer(IdMixin, serializers.ModelSerializer):
    class Meta:
        model = AttendanceSession
        fields = ["id", "joined_at", "left_at", "duration_seconds"]


class CourseAttendanceSerializer(_StudentRow):
    present = serializers.IntegerField(read_only=True)
    left_early = serializers.IntegerField(read_only=True)
    missed = serializers.SerializerMethodField()
    last_joined_at = serializers.DateTimeField(source="last_joined", read_only=True)

    class Meta:
        model = Enrollment
        fields = [
            "id", "student_id", "student", "student_email", "present", "left_early", "missed",
            "duration_seconds", "last_joined_at",
        ]  # fmt: skip

    def get_missed(self, obj) -> int:
        return max(0, self.context["held"][obj.pk] - obj.present - obj.left_early)


class StudentClassSerializer(IdMixin, serializers.ModelSerializer):
    """One class that has ended, and whether one student was there."""

    course = serializers.CharField(source="course.title")
    course_id = serializers.UUIDField(source="course.public_id")
    subject = serializers.CharField(source="lesson.subject.title")
    status = serializers.CharField(source="result")
    joined_at = serializers.DateTimeField()
    left_at = serializers.DateTimeField()
    duration_seconds = serializers.IntegerField(source="seconds")

    class Meta:
        model = LiveClass
        fields = [
            "id", "title", "course", "course_id", "subject", "scheduled_at", "status",
            "joined_at", "left_at", "duration_seconds",
        ]  # fmt: skip
        read_only_fields = fields


class ChatSerializer(IdMixin, serializers.ModelSerializer):
    """The same shape as a message in the room."""

    name = serializers.CharField(
        source="participant.membership.user.full_name", default="", read_only=True
    )
    role = serializers.CharField(source="participant.role", default="", read_only=True)
    text = serializers.CharField(source="data.text", read_only=True)
    at = serializers.DateTimeField(source="occurred_at", read_only=True)

    class Meta:
        model = LiveClassEvent
        fields = ["id", "name", "role", "text", "at"]
        read_only_fields = fields


class ClassRecordingSerializer(IdMixin, serializers.ModelSerializer):
    started_by = serializers.CharField(source="started_by.full_name", default="", read_only=True)
    material = serializers.UUIDField(source="material.public_id", default=None, read_only=True)

    class Meta:
        model = ClassRecording
        fields = [
            "id", "status", "started_by", "started_at", "stopped_at", "completed_at",
            "duration_seconds", "file_size", "error", "material",
        ]  # fmt: skip
        read_only_fields = fields


class MyLiveClassSerializer(IdMixin, serializers.ModelSerializer):
    """Student view of a live class: hides room, link, and recording when lesson is locked."""

    course = serializers.UUIDField(source="course.public_id", read_only=True)
    course_title = serializers.CharField(source="course.title", read_only=True)
    subject = serializers.UUIDField(source="lesson.subject.public_id", read_only=True)
    subject_title = serializers.CharField(source="lesson.subject.title", read_only=True)
    lesson = serializers.UUIDField(source="lesson.public_id", read_only=True)
    lesson_title = serializers.CharField(source="lesson.title", read_only=True)
    topic = serializers.UUIDField(source="topic.public_id", default=None, read_only=True)
    topic_title = serializers.CharField(source="topic.title", default="", read_only=True)
    host_name = serializers.CharField(source="host.full_name", default="", read_only=True)
    can_attend = serializers.SerializerMethodField()
    is_locked = serializers.SerializerMethodField()
    lock_reason = serializers.SerializerMethodField()
    can_join = serializers.SerializerMethodField()
    room_name = serializers.SerializerMethodField()
    recording = serializers.SerializerMethodField()
    attendance = serializers.SerializerMethodField()

    class Meta:
        model = LiveClass
        fields = [
            "id",
            "course",
            "course_title",
            "subject",
            "subject_title",
            "lesson",
            "lesson_title",
            "topic",
            "topic_title",
            "title",
            "description",
            "scheduled_at",
            "duration_minutes",
            "status",
            "host_name",
            "started_at",
            "ended_at",
            "can_attend",
            "is_locked",
            "lock_reason",
            "can_join",
            "room_name",
            "recording",
            "attendance",
        ]
        read_only_fields = fields

    def _access(self, obj) -> tuple[bool, str]:
        cache = self.context.setdefault("_access_cache", {})
        if obj.pk not in cache:
            enrollment = self.context["enrollments"][obj.course_id]
            lessons = self.context["lessons_by_course"][obj.course_id]
            cache[obj.pk] = selectors.student_live_access(obj, enrollment, lessons=lessons)
        return cache[obj.pk]

    def get_can_attend(self, obj) -> bool:
        return self._access(obj)[0]

    def get_is_locked(self, obj) -> bool:
        return not self._access(obj)[0]

    def get_lock_reason(self, obj) -> str:
        return self._access(obj)[1]

    def get_can_join(self, obj) -> bool:
        return (
            self._access(obj)[0]
            and obj.status == LiveClass.Status.LIVE
            and obj.pk not in self.context["removed"]
        )

    def get_room_name(self, obj) -> str:
        return obj.room_name if self._access(obj)[0] else ""

    def get_recording(self, obj):
        video = obj.recording
        if not self._access(obj)[0] or not video or not video.ready:
            return None
        if video.status != Material.Status.PUBLISHED:
            return None  # hidden by the teacher
        ctx = {"membership": self.context["membership"]}
        return MaterialSerializer(obj.recording, context=ctx).data

    def get_attendance(self, obj):
        att: LiveAttendance | None = self.context.get("attendances", {}).get(obj.pk)
        if att is None:
            return None
        return {
            "status": att.status,
            "joined_at": att.joined_at,
            "left_at": att.left_at,
            "duration_seconds": att.duration_seconds,
        }


class NotificationSerializer(IdMixin, serializers.ModelSerializer):
    live_class_id = serializers.UUIDField(
        source="live_class.public_id", default=None, read_only=True
    )

    class Meta:
        model = Notification
        fields = [
            "id", "kind", "title", "body", "link", "scheduled_at", "live_class_id", "read_at",
            "created_at",
        ]  # fmt: skip
        read_only_fields = fields
