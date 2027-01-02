"""Adding and managing people inside an academy, with the guards from docs/04 section 5."""

from django.db import transaction

from common import audit
from common.exceptions import BusinessError
from home_auth.models import User, UserManager
from home_auth.services import queue_invite
from rbac.models import Membership, Permission, Role, RoleAssignmentLog
from rbac.selectors import PEOPLE, role_permissions
from tenants.models import AcademySubscription
from tenants.services import check_limit

LIMITED = {"student": "students", "trainer": "trainers"}


def check_can_grant(actor: Membership, codenames) -> None:
    """Nobody can hand out, or manage, more than they hold themselves."""
    if set(codenames) - role_permissions(actor.role):
        raise BusinessError("This role has permissions that you do not have yourself.")


def default_role(kind: str) -> Role:
    return Role.objects.get(base_type=kind, is_system=True)


@transaction.atomic
def add_people(
    academy, *, actor: Membership, kind: str, people: list[dict], role: Role | None = None,
    employee=None,
) -> list[Membership]:  # fmt: skip
    """Invite one or many people. All or nothing. Trainers and staff get an HR record, unless
    `employee` is the one they have already."""
    from hr.people import employ

    role = role or default_role(kind)
    if role.base_type not in PEOPLE[kind]:
        raise BusinessError("This role cannot be used here.")
    check_can_grant(actor, role_permissions(role))
    if kind in LIMITED:
        # Lock the subscription so simultaneous requests cannot pass the limit together.
        AcademySubscription.objects.select_for_update().get(academy=academy)
        check_limit(academy, LIMITED[kind], adding=len(people))
    created = []
    for person in people:
        email = UserManager.clean_email(person["email"])
        phone = person.get("phone") or None
        user = User.objects.filter(email=email).first()
        if user is None:
            if phone and User.objects.filter(phone=phone).exists():
                raise BusinessError(f"{email}: that phone number is already in use.")
            user = User.objects.create_user(email, full_name=person["full_name"], phone=phone)
        elif not user.is_active:
            raise BusinessError(f"{email}: this account is locked.")
        if Membership.objects.filter(user=user).exists():
            raise BusinessError(f"{email} is already in your academy.")
        membership = Membership.objects.create(
            academy=academy, user=user, role=role, invited_by=actor.user
        )
        audit.record(
            f"{kind}.invited",
            membership,
            actor=actor.user,
            academy=academy,
            after={"email": email, "role": role.name},
        )
        if kind != "student":
            employ(membership, employee=employee)
        queue_invite(membership)
        created.append(membership)
    return created


@transaction.atomic
def update_person(membership: Membership, *, actor: Membership, full_name: str, phone: str | None):
    """Name and phone belong to the person, so an academy edits them only for its own people."""
    user = membership.user
    others = Membership.objects.all_tenants().filter(user=user).exclude(pk=membership.pk)
    if user.is_platform_admin or others.exists():
        raise BusinessError("This person also belongs to another academy, so you cannot edit them.")
    check_can_grant(actor, role_permissions(membership.role))
    phone = phone or None
    if phone and User.objects.filter(phone=phone).exclude(pk=user.pk).exists():
        raise BusinessError("That phone number is already in use.")
    before = audit.snapshot(user, ["full_name", "phone"])
    user.full_name, user.phone = full_name, phone
    user.save(update_fields=["full_name", "phone", "updated_at"])
    audit.record(
        "member.updated",
        membership,
        actor=actor.user,
        academy=membership.academy,
        before=before,
        after=audit.snapshot(user, ["full_name", "phone"]),
    )
    return membership


def _guard_last_admin(membership: Membership) -> None:
    if membership.role.base_type != Role.BaseType.ACADEMY_ADMIN:
        return
    admins = Membership.objects.select_for_update().filter(
        role__base_type=Role.BaseType.ACADEMY_ADMIN, status=Membership.Status.ACTIVE
    )
    if not [a for a in admins if a.pk != membership.pk]:
        raise BusinessError("An academy needs at least one active Academy Admin.")


@transaction.atomic
def set_status(membership: Membership, *, actor: Membership, active: bool) -> Membership:
    if membership.pk == actor.pk:
        raise BusinessError("You cannot suspend yourself.")
    check_can_grant(actor, role_permissions(membership.role))
    if membership.status == Membership.Status.INVITED:
        raise BusinessError("This person has not accepted the invite yet.")
    if active:
        if (kind := membership.role.base_type) in LIMITED:
            if membership.status == Membership.Status.SUSPENDED:
                AcademySubscription.objects.select_for_update().get(academy=membership.academy)
                check_limit(membership.academy, LIMITED[kind])
    else:
        _guard_last_admin(membership)
    before = {"status": membership.status}
    membership.status = Membership.Status.ACTIVE if active else Membership.Status.SUSPENDED
    membership.save()
    audit.record(
        "member.activated" if active else "member.suspended",
        membership,
        actor=actor.user,
        academy=membership.academy,
        before=before,
        after={"status": membership.status},
    )
    return membership


@transaction.atomic
def resend_invite(membership: Membership, *, actor: Membership) -> None:
    if membership.status != Membership.Status.INVITED:
        raise BusinessError("This person has already accepted the invite.")
    audit.record("member.invite_resent", membership, actor=actor.user, academy=membership.academy)
    queue_invite(membership)


@transaction.atomic
def assign_role(membership: Membership, role: Role, *, actor: Membership) -> Membership:
    if membership.pk == actor.pk:
        raise BusinessError("You cannot change your own role.")
    staff = PEOPLE["staff"]
    if membership.role.base_type not in staff or role.base_type not in staff:
        raise BusinessError("Roles can be changed for staff only.")
    check_can_grant(actor, role_permissions(membership.role) | role_permissions(role))
    if role.base_type != Role.BaseType.ACADEMY_ADMIN:
        _guard_last_admin(membership)
    old, membership.role = membership.role, role
    membership.save()
    RoleAssignmentLog.objects.create(
        academy=membership.academy,
        membership=membership,
        old_role=old,
        new_role=role,
        changed_by=actor.user,
    )
    audit.record(
        "member.role_changed",
        membership,
        actor=actor.user,
        academy=membership.academy,
        before={"role": old.name},
        after={"role": role.name},
    )
    return membership


@transaction.atomic
def save_role(
    academy, *, actor: Membership, name: str, codenames: list[str], role: Role | None = None
) -> Role:
    """Create a custom role, or edit one. System roles keep their name."""
    check_can_grant(actor, codenames)
    before = {}
    if role is None:
        role = Role(academy=academy, base_type=Role.BaseType.CUSTOM, created_by=actor.user)
    else:
        if role.pk == actor.role_id:
            raise BusinessError("You cannot edit your own role.")
        if role.base_type in (Role.BaseType.ACADEMY_ADMIN, Role.BaseType.STUDENT):
            raise BusinessError("This role is fixed and cannot be edited.")
        check_can_grant(actor, role_permissions(role))
        before = {"name": role.name, "permissions": sorted(role_permissions(role))}
        if role.is_system:
            name = role.name
    role.name = name
    role.save()
    role.permissions.set(Permission.objects.filter(codename__in=codenames))
    role.save()  # after the permissions change, so cached permissions are dropped
    audit.record(
        "role.updated" if before else "role.created",
        role,
        actor=actor.user,
        academy=academy,
        before=before,
        after={"name": name, "permissions": sorted(codenames)},
    )
    return role


@transaction.atomic
def delete_role(role: Role, *, actor: Membership) -> None:
    if role.is_system:
        raise BusinessError("Built-in roles cannot be deleted.")
    if Membership.objects.filter(role=role).exists():
        raise BusinessError("People still have this role. Give them another one first.")
    audit.record("role.deleted", role, actor=actor.user, academy=role.academy)
    role.delete()
