"""HR beside pay and leave: hiring, reviews, training, what people are lent, and notices."""

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from common.models import StoredFile, TenantOwnedModel
from hr.models import Department, Employee, money, user_link

STARS = [MinValueValidator(1), MaxValueValidator(5)]


def stars() -> models.PositiveSmallIntegerField:
    return models.PositiveSmallIntegerField(null=True, blank=True, validators=STARS)


# --- hiring ---------------------------
class Vacancy(TenantOwnedModel):
    title = models.CharField(max_length=120)
    department = models.ForeignKey(
        Department, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    type = models.CharField(
        max_length=10, choices=Employee.Type.choices, default=Employee.Type.PERMANENT
    )
    openings = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1)])
    about = models.TextField(blank=True, max_length=5000)
    closes_on = models.DateField(null=True, blank=True)
    is_open = models.BooleanField(default=True)

    class Meta:
        verbose_name_plural = "vacancies"
        ordering = ["-is_open", "-created_at", "-id"]

    def __str__(self):
        return self.title


class Candidate(TenantOwnedModel):
    class Stage(models.TextChoices):
        APPLIED = "applied", "Applied"
        SHORTLISTED = "shortlisted", "Shortlisted"
        INTERVIEW = "interview", "Interview"
        SELECTED = "selected", "Selected"
        REJECTED = "rejected", "Rejected"
        HIRED = "hired", "Hired"

    vacancy = models.ForeignKey(Vacancy, on_delete=models.CASCADE, related_name="candidates")
    name = models.CharField(max_length=150)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    source = models.CharField(max_length=60, blank=True)
    note = models.TextField(blank=True, max_length=2000)
    stage = models.CharField(max_length=11, choices=Stage.choices, default=Stage.APPLIED)
    employee = models.OneToOneField(
        Employee, null=True, blank=True, on_delete=models.SET_NULL, related_name="candidate"
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["academy", "stage", "-created_at"])]

    def __str__(self):
        return self.name


class Resume(StoredFile):
    FOLDER = "candidates"

    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name="files")


class Interview(TenantOwnedModel):
    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name="interviews")
    interviewer = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="interviews")
    at = models.DateTimeField()
    place = models.CharField(max_length=300, blank=True)  # a room, or a link
    score = stars()
    feedback = models.TextField(blank=True, max_length=2000)

    class Meta:
        ordering = ["-at", "-id"]
        indexes = [models.Index(fields=["interviewer", "-at"])]

    def __str__(self):
        return f"{self.candidate_id} at {self.at}"


# --- reviews and goals ---------------------------
class Criterion(TenantOwnedModel):
    """What people are rated on. The weight is how much it counts."""

    class For(models.TextChoices):
        EVERYONE = "", "Everyone"
        TRAINER = "trainer", "Trainers"
        STAFF = "staff", "Everyone but trainers"

    name = models.CharField(max_length=100)
    whom = models.CharField(max_length=7, choices=For.choices, blank=True, default="")
    weight = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(10)]
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name_plural = "criteria"
        ordering = ["id"]

    def __str__(self):
        return self.name


class ReviewRound(TenantOwnedModel):
    """Everyone's review for a month, a year or any other time."""

    name = models.CharField(max_length=80)
    first = models.DateField()
    last = models.DateField()
    is_open = models.BooleanField(default=True)

    class Meta:
        ordering = ["-last", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(last__gte=models.F("first")), name="review_round_ends_after_start"
            )
        ]

    def __str__(self):
        return self.name


class Review(TenantOwnedModel):
    class Status(models.TextChoices):
        SELF = "self", "Waiting for their own part"
        MANAGER = "manager", "Waiting for the reviewer"
        DONE = "done", "Done"

    class Advice(models.TextChoices):
        NONE = "", "Nothing"
        RAISE = "raise", "A raise"
        PROMOTION = "promotion", "A promotion"
        TRAINING = "training", "Training"
        WATCH = "watch", "Help to improve"

    round = models.ForeignKey(ReviewRound, on_delete=models.CASCADE, related_name="reviews")
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="reviews")
    reviewer = models.ForeignKey(
        Employee, null=True, blank=True, on_delete=models.SET_NULL, related_name="reviewing"
    )
    status = models.CharField(max_length=7, choices=Status.choices, default=Status.SELF)
    own_words = models.TextField(blank=True, max_length=3000)
    feedback = models.TextField(blank=True, max_length=3000)
    rating = models.DecimalField(max_digits=3, decimal_places=2, null=True, blank=True)
    advice = models.CharField(max_length=9, choices=Advice.choices, blank=True, default="")
    raise_percent = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)]
    )
    done_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]
        indexes = [models.Index(fields=["reviewer", "status"])]
        constraints = [
            models.UniqueConstraint(fields=["round", "employee"], name="one_review_per_round")
        ]

    def __str__(self):
        return f"{self.employee_id} in {self.round_id}"


class ReviewScore(TenantOwnedModel):
    review = models.ForeignKey(Review, on_delete=models.CASCADE, related_name="scores")
    name = models.CharField(max_length=100)
    weight = models.PositiveSmallIntegerField(default=1)
    own = stars()
    given = stars()

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.name


class Goal(TenantOwnedModel):
    """A target with a number, such as 30 new admissions."""

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="goals")
    name = models.CharField(max_length=150)
    target = money()
    reached = money(default=0)
    unit = models.CharField(max_length=20, blank=True)
    due_on = models.DateField()

    class Meta:
        ordering = ["-due_on", "-id"]

    def __str__(self):
        return self.name


# --- training ---------------------------
class Training(TenantOwnedModel):
    name = models.CharField(max_length=120)
    about = models.TextField(blank=True, max_length=3000)
    given_by = models.CharField(max_length=120, blank=True)
    place = models.CharField(max_length=300, blank=True)
    first = models.DateField()
    last = models.DateField()

    class Meta:
        ordering = ["-first", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(last__gte=models.F("first")), name="training_ends_after_start"
            )
        ]

    def __str__(self):
        return self.name


class Trainee(TenantOwnedModel):
    class Status(models.TextChoices):
        PLANNED = "planned", "Planned"
        ATTENDED = "attended", "Attended"
        COMPLETED = "completed", "Completed"
        ABSENT = "absent", "Did not come"

    training = models.ForeignKey(Training, on_delete=models.CASCADE, related_name="people")
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="trainings")
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.PLANNED)
    score = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MaxValueValidator(100)]
    )

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["training", "employee"], name="once_in_a_training")
        ]

    def __str__(self):
        return f"{self.employee_id} in {self.training_id}"


# --- what people are lent ---------------------------
class Asset(TenantOwnedModel):
    class Kind(models.TextChoices):
        COMPUTER = "computer", "Computer"
        PHONE = "phone", "Phone"
        ID_CARD = "id_card", "ID card"
        KEY = "key", "Key"
        BOOK = "book", "Book or teaching material"
        EQUIPMENT = "equipment", "Equipment"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        FREE = "free", "Free"
        LENT = "lent", "With someone"
        DAMAGED = "damaged", "Damaged"
        GONE = "gone", "Lost or thrown away"

    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=9, choices=Kind.choices)
    tag = models.CharField(max_length=60, blank=True)  # a serial number or sticker
    value = money(null=True, blank=True)
    note = models.CharField(max_length=300, blank=True)
    status = models.CharField(max_length=7, choices=Status.choices, default=Status.FREE)
    holder = models.ForeignKey(
        Employee, null=True, blank=True, on_delete=models.RESTRICT, related_name="assets"
    )

    class Meta:
        ordering = ["name", "id"]
        indexes = [models.Index(fields=["academy", "status"])]
        constraints = [
            models.CheckConstraint(
                condition=Q(status="lent", holder__isnull=False)
                | (~Q(status="lent") & Q(holder=None)),
                name="lent_asset_has_a_holder",
            )
        ]

    def __str__(self):
        return f"{self.name} {self.tag}".strip()


class AssetMove(TenantOwnedModel):
    """What happened to it: given, taken back, damaged, repaired, gone."""

    asset = models.ForeignKey(Asset, on_delete=models.CASCADE, related_name="moves")
    employee = models.ForeignKey(
        Employee, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    what = models.CharField(max_length=20)
    day = models.DateField()
    note = models.CharField(max_length=300, blank=True)
    by_user = user_link()

    class Meta:
        ordering = ["-day", "-id"]

    def __str__(self):
        return f"{self.asset_id}: {self.what}"


# --- notices and feedback ---------------------------
class Notice(TenantOwnedModel):
    class Kind(models.TextChoices):
        NEWS = "news", "Announcement"
        CIRCULAR = "circular", "Circular"
        POLICY = "policy", "Policy"

    kind = models.CharField(max_length=8, choices=Kind.choices)
    title = models.CharField(max_length=150)
    body = models.TextField(blank=True)
    department = models.ForeignKey(  # empty is everyone
        Department, null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
    must_agree = models.BooleanField(default=False)
    by_user = user_link()

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return self.title


class NoticeFile(StoredFile):
    FOLDER = "notices"

    notice = models.ForeignKey(Notice, on_delete=models.CASCADE, related_name="files")


class NoticeRead(TenantOwnedModel):
    notice = models.ForeignKey(Notice, on_delete=models.CASCADE, related_name="reads")
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="+")
    agreed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["notice", "employee"], name="read_a_notice_once")
        ]

    def __str__(self):
        return f"{self.notice_id} {self.employee_id}"


class Feedback(TenantOwnedModel):
    """A complaint or an idea. An anonymous one keeps nothing about who sent it."""

    class Kind(models.TextChoices):
        COMPLAINT = "complaint", "Complaint"
        IDEA = "idea", "Idea"
        OTHER = "other", "Other"

    kind = models.CharField(max_length=9, choices=Kind.choices)
    body = models.TextField(max_length=5000)
    employee = models.ForeignKey(
        Employee, null=True, blank=True, on_delete=models.CASCADE, related_name="feedback"
    )
    answer = models.TextField(blank=True, max_length=3000)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name_plural = "feedback"
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.get_kind_display()} {self.created_at:%Y-%m-%d}"
