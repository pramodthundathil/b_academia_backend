from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS, BasePermission

from rbac.selectors import role_permissions

ANY_MEMBER = "*"


class HasAcademyPermission(BasePermission):
    """Checks `required` on the view: {action or method: codename}, or several codenames
    of which one is enough. Anything unlisted is refused."""

    def has_permission(self, request, view) -> bool:
        membership = getattr(request, "membership", None)
        if membership is None:
            return False
        action = getattr(view, "action", None) or request.method.lower()
        needed = getattr(view, "required", {}).get(action)
        if needed is None:
            return False
        if request.method not in SAFE_METHODS and request.academy.status == "suspended":
            if not getattr(view, "allowed_when_suspended", False):
                raise PermissionDenied(
                    "Your academy is suspended, so changes are turned off.", "academy_suspended"
                )
        if needed == ANY_MEMBER:
            return True
        codes = {needed} if isinstance(needed, str) else set(needed)
        return not codes.isdisjoint(role_permissions(membership.role))


def can(request, codename: str) -> bool:
    return codename in role_permissions(request.membership.role)
