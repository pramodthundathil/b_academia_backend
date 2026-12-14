from rbac.catalog import CATALOG, DEFAULT_ROLES
from rbac.models import Permission, Role


def sync_permissions() -> int:
    """Bring the Permission table in line with the catalog. Safe to run any time."""
    Permission.objects.bulk_create(
        [Permission(codename=c, module=m) for c, m in CATALOG.items()],
        update_conflicts=True,
        unique_fields=["codename"],
        update_fields=["module"],
    )
    Permission.objects.exclude(codename__in=CATALOG).delete()
    return len(CATALOG)


def seed_default_roles(academy, created_by=None) -> dict[str, Role]:
    """Create the four system roles with their default permissions. Returns them by base type."""
    by_code = {p.codename: p for p in Permission.objects.all()}
    roles = {}
    for name, base_type, codes in DEFAULT_ROLES:
        role = Role.objects.create(
            academy=academy, name=name, base_type=base_type, is_system=True, created_by=created_by
        )
        role.permissions.set([by_code[c] for c in codes])
        roles[base_type] = role
    return roles
