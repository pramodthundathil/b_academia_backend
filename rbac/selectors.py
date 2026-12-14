from django.core.cache import cache

from rbac.models import Membership, Role

PEOPLE = {
    "student": [Role.BaseType.STUDENT],
    "trainer": [Role.BaseType.TRAINER],
    "staff": [Role.BaseType.ACADEMY_ADMIN, Role.BaseType.STAFF, Role.BaseType.CUSTOM],
}


def role_permissions(role: Role) -> frozenset[str]:
    # The role's update time is in the key, so editing a role takes effect at once.
    key = f"a:{role.academy_id}:perm:{role.pk}:{role.updated_at.timestamp()}"
    found = cache.get(key)
    if found is None:
        found = frozenset(role.permissions.values_list("codename", flat=True))
        cache.set(key, found, 600)
    return found


def people(kind: str):
    return Membership.objects.filter(role__base_type__in=PEOPLE[kind]).select_related(
        "user", "role"
    )


def active_memberships(user):
    """Every academy this person can sign in to."""
    return (
        Membership.objects.all_tenants()
        .filter(user=user, status=Membership.Status.ACTIVE, user__is_active=True)
        .exclude(academy__status="cancelled")
        .select_related("user", "role", "academy")
        .order_by("academy__name")
    )
