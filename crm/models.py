import secrets

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from common.models import TenantOwnedModel


class Stage(TenantOwnedModel):
    """A step a lead goes through. Each academy names and orders its own."""

    class Kind(models.TextChoices):
        OPEN = "open", "Open"
        WON = "won", "Won"
        LOST = "lost", "Lost"

    name = models.CharField(max_length=40)
    kind = models.CharField(max_length=4, choices=Kind.choices, default=Kind.OPEN)
    order = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ["order", "id"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "name"], name="stage_name_per_academy"),
            models.UniqueConstraint(
                fields=["academy", "kind"],
                condition=~Q(kind="open"),
                name="one_won_and_one_lost_stage",
            ),
        ]

    def __str__(self):
        return self.name


class Source(models.TextChoices):
    WALK_IN = "walk_in", "Walk-in"
    PHONE = "phone", "Phone call"
    WEBSITE = "website", "Website"
    FACEBOOK = "facebook", "Facebook"
    INSTAGRAM = "instagram", "Instagram"
    GOOGLE = "google", "Google"
    WHATSAPP = "whatsapp", "WhatsApp"
    REFERRAL = "referral", "Referral"
    EVENT = "event", "Event"
    OTHER = "other", "Other"


class CallStatus(models.TextChoices):
    CONNECTED = "connected", "Connected"
    NO_ANSWER = "no_answer", "No answer"
    BUSY = "busy", "Busy"
    SWITCHED_OFF = "switched_off", "Switched off"
    CALL_BACK = "call_back", "Asked to call back"
    WRONG_NUMBER = "wrong_number", "Wrong number"


def new_token() -> str:
    return secrets.token_urlsafe(32)


class Integration(TenantOwnedModel):
    """An address of this academy that a website or another service sends its leads to."""

    name = models.CharField(max_length=80)
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.WEBSITE)
    token = models.CharField(max_length=64, unique=True, default=new_token)
    assign_to = models.ForeignKey(
        "rbac.Membership", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    is_active = models.BooleanField(default=True)
    received = models.PositiveIntegerField(default=0)
    last_received_at = models.DateTimeField(null=True, blank=True)
    # For a Facebook Page, which Meta tells us about instead of sending to our address.
    page_id = models.CharField(max_length=40, blank=True, editable=False)
    access_token = models.TextField(blank=True, editable=False)  # never leaves the server
    problem = models.CharField(max_length=300, blank=True, editable=False)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            # Across all academies: this is what keeps a Page's leads with one of them.
            models.UniqueConstraint(
                fields=["page_id"], condition=~Q(page_id=""), name="one_academy_per_page"
            )
        ]

    def __str__(self):
        return self.name


class MetaLead(TenantOwnedModel):
    """A lead Meta told us about. Kept until its answers have been fetched."""

    integration = models.ForeignKey(Integration, on_delete=models.CASCADE, related_name="+")
    lead_id = models.CharField(max_length=40, unique=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_try_at = models.DateTimeField(default=timezone.now)
    done_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]
        indexes = [
            models.Index(
                fields=["next_try_at"], condition=Q(done_at=None), name="meta_leads_waiting"
            )
        ]

    def __str__(self):
        return self.lead_id


class Lead(TenantOwnedModel):
    """Someone who may join the academy."""

    name = models.CharField(max_length=150)
    phone = models.CharField(max_length=20, blank=True)
    phone_key = models.CharField(max_length=10, blank=True, editable=False)  # see services.key_of
    email = models.EmailField(blank=True)
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.OTHER)
    course = models.ForeignKey(
        "courses.Course", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    stage = models.ForeignKey(Stage, on_delete=models.RESTRICT, related_name="leads")
    assigned_to = models.ForeignKey(
        "rbac.Membership", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    next_follow_up_at = models.DateTimeField(null=True, blank=True)
    # Without a time it is due any time that day, and the field above holds the day's last second.
    follow_up_has_time = models.BooleanField(default=True)
    reminded_at = models.DateTimeField(null=True, blank=True)  # of the next follow-up
    # WhatsApp: its id for this person, when they last wrote, and the latest message either way.
    wa_user_id = models.CharField(max_length=150, blank=True)
    wa_inbound_at = models.DateTimeField(null=True, blank=True)
    wa_last_at = models.DateTimeField(null=True, blank=True)
    wa_unread = models.BooleanField(default=False)
    last_call_status = models.CharField(max_length=12, choices=CallStatus.choices, blank=True)
    last_call_at = models.DateTimeField(null=True, blank=True)
    lost_reason = models.CharField(max_length=300, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    student = models.ForeignKey(
        "rbac.Membership", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["academy", "-created_at", "-id"]),
            models.Index(fields=["academy", "stage", "-created_at"]),
            models.Index(fields=["academy", "assigned_to", "-created_at"]),
            models.Index(fields=["academy", "last_call_status", "-created_at"]),
            models.Index(fields=["academy", "assigned_to", "closed_at"]),
            models.Index(fields=["academy", "next_follow_up_at"]),
            models.Index(fields=["academy", "phone_key"]),
            models.Index(fields=["academy", "email"]),
            models.Index(
                fields=["academy", "-wa_last_at"],
                condition=Q(wa_last_at__isnull=False),
                name="lead_whatsapp_chats",
            ),
            models.Index(
                fields=["academy", "wa_user_id"],
                condition=~Q(wa_user_id=""),
                name="lead_whatsapp_person",
            ),
            models.Index(
                fields=["next_follow_up_at"],
                condition=Q(reminded_at__isnull=True, next_follow_up_at__isnull=False),
                name="lead_reminders_to_send",
            ),
        ]

    def __str__(self):
        return self.name


class Activity(TenantOwnedModel):
    """One thing that happened with a lead: a call, a note, or a change."""

    class Kind(models.TextChoices):
        CREATED = "created", "Added"
        ENQUIRY = "enquiry", "Enquired"
        CALL = "call", "Call"
        NOTE = "note", "Note"
        STAGE = "stage", "Stage changed"
        ASSIGNED = "assigned", "Assigned"
        FOLLOW_UP = "follow_up", "Follow-up"
        CONVERTED = "converted", "Became a student"

    class Direction(models.TextChoices):
        OUTGOING = "outgoing", "Outgoing"
        INCOMING = "incoming", "Incoming"

    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="activities")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    text = models.TextField(blank=True)
    direction = models.CharField(max_length=8, choices=Direction.choices, blank=True)
    call_status = models.CharField(max_length=12, choices=CallStatus.choices, blank=True)
    duration_minutes = models.PositiveSmallIntegerField(null=True, blank=True)
    by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    # The sender's own id for an enquiry, so the same one sent twice is kept once.
    reference = models.CharField(max_length=150, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["academy", "reference"],
                condition=~Q(reference=""),
                name="one_activity_per_reference",
            )
        ]
        indexes = [
            models.Index(fields=["lead", "-created_at", "-id"]),
            models.Index(fields=["academy", "kind", "-created_at", "-id"]),
            models.Index(fields=["academy", "by_user", "kind", "created_at"]),
        ]

    def __str__(self):
        return f"{self.kind} {self.lead_id}"


class FollowUp(TenantOwnedModel):
    """One promise to contact a lead: when it was due, who planned it, and how it ended.
    The open one is also on the lead itself, where lists filter and sort by it."""

    class Status(models.TextChoices):
        PLANNED = "planned", "Planned"
        DONE = "done", "Done"
        MOVED = "moved", "Moved to another time"
        CANCELLED = "cancelled", "Cancelled"

    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="follow_ups")
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.PLANNED)
    due_at = models.DateTimeField()
    has_time = models.BooleanField(default=True)  # as Lead.follow_up_has_time
    # The entries in the history that started and ended it. They say who, when and what was said.
    planned_in = models.OneToOneField(
        Activity, null=True, on_delete=models.SET_NULL, related_name="planned"
    )
    ended_in = models.OneToOneField(
        Activity, null=True, on_delete=models.SET_NULL, related_name="ended"
    )
    days_late = models.PositiveIntegerField(default=0)  # when done, in the academy's own days

    class Meta:
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["lead"], condition=Q(status="planned"), name="one_open_follow_up_per_lead"
            )
        ]
        indexes = [models.Index(fields=["lead", "-id"])]

    def __str__(self):
        return f"{self.status} {self.lead_id}"


class WhatsAppAccount(TenantOwnedModel):
    """The academy's own WhatsApp number. The secrets never leave the server."""

    waba_id = models.CharField(max_length=40)  # Meta's "WhatsApp Business Account ID"
    phone_number_id = models.CharField(max_length=40, unique=True)  # one academy per number
    access_token = models.TextField()
    app_secret = models.CharField(max_length=200)
    token = models.CharField(max_length=64, unique=True, default=new_token)  # in our address
    verify_token = models.CharField(max_length=64, default=new_token)
    display_number = models.CharField(max_length=30, blank=True)
    verified_name = models.CharField(max_length=150, blank=True)
    assign_to = models.ForeignKey(
        "rbac.Membership", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    problem = models.CharField(max_length=300, blank=True)
    templates_synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["academy"], name="one_whatsapp_per_academy")]

    def __str__(self):
        return self.display_number or self.phone_number_id


class WhatsAppTemplate(TenantOwnedModel):
    """A copy of a template the academy made at WhatsApp, which also approves it."""

    account = models.ForeignKey(WhatsAppAccount, on_delete=models.CASCADE, related_name="templates")
    name = models.CharField(max_length=512)
    language = models.CharField(max_length=20)
    category = models.CharField(max_length=20, blank=True)
    status = models.CharField(max_length=20)
    header = models.TextField(blank=True)
    body = models.TextField(blank=True)
    footer = models.TextField(blank=True)
    variables = models.JSONField(default=list)  # [{"where": "body", "name": "1"}]
    is_named = models.BooleanField(default=False)
    blocked = models.CharField(max_length=120, blank=True)

    class Meta:
        ordering = ["name", "language", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["account", "name", "language"], name="one_template_per_language"
            )
        ]

    def __str__(self):
        return self.name


class WhatsAppMessage(TenantOwnedModel):
    class Status(models.TextChoices):
        RECEIVED = "received", "Received"
        QUEUED = "queued", "Waiting"
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        DELIVERED = "delivered", "Delivered"
        READ = "read", "Read"
        FAILED = "failed", "Failed"

    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="whatsapp_messages")
    is_ours = models.BooleanField(default=False)
    text = models.TextField()
    template_name = models.CharField(max_length=512, blank=True)
    template = models.JSONField(null=True, blank=True)  # as WhatsApp wants it
    wa_id = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices)
    error = models.CharField(max_length=300, blank=True)
    by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["academy", "wa_id"], condition=~Q(wa_id=""), name="one_row_per_whatsapp_id"
            )
        ]
        indexes = [
            models.Index(fields=["lead", "-created_at", "-id"]),
            models.Index(
                fields=["created_at"],
                condition=Q(status__in=["queued", "sending"]),
                name="whatsapp_to_deliver",
            ),
        ]

    def __str__(self):
        return self.text[:50]
