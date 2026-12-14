import uuid

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.db import models
from django.db.models.functions import Lower


class UserManager(BaseUserManager):
    use_in_migrations = True

    @staticmethod
    def clean_email(email: str) -> str:
        return (email or "").strip().lower()

    def get_by_natural_key(self, username):
        return self.get(email=self.clean_email(username))

    def create_user(self, email, password=None, **extra):
        email = self.clean_email(email)
        if not email:
            raise ValueError("An email address is required")
        user = self.model(email=email, **extra)
        user.set_password(password)  # None -> unusable password
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra):
        flags = {
            "is_staff": True,
            "is_superuser": True,
            "is_platform_admin": True,
            "email_verified": True,
        }
        return self.create_user(email, password, **{**extra, **flags})


class User(AbstractBaseUser, PermissionsMixin):
    """One login per person. What they may do in an academy comes from rbac.Membership."""

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    email = models.EmailField(unique=True)
    phone = models.CharField(max_length=20, unique=True, null=True, blank=True)
    full_name = models.CharField(max_length=150)
    avatar = models.CharField(max_length=255, blank=True, help_text="Storage key")
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False, help_text="Can open the developer admin")
    is_platform_admin = models.BooleanField(default=False, help_text="Super Admin")
    email_verified = models.BooleanField(default=False)
    phone_verified = models.BooleanField(default=False)
    locale = models.CharField(max_length=10, default="en")
    timezone = models.CharField(max_length=64, default="Asia/Kolkata")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = UserManager()

    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS = ["full_name"]

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [models.UniqueConstraint(Lower("email"), name="user_email_ci_unique")]
        indexes = [models.Index(fields=["-created_at", "-id"])]

    def __str__(self):
        return f"{self.full_name} ({self.email})"

    def clean(self):
        super().clean()
        self.email = UserManager.clean_email(self.email)

    def save(self, *args, **kwargs):
        self.email = UserManager.clean_email(self.email)
        self.phone = self.phone or None
        super().save(*args, **kwargs)

    def get_short_name(self):
        return self.full_name.split(" ")[0]


class LoginHistory(models.Model):
    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.CASCADE)
    identifier = models.CharField(max_length=254)
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    success = models.BooleanField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["identifier", "success", "created_at"]),
            models.Index(fields=["user", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.identifier} {'ok' if self.success else 'failed'}"
