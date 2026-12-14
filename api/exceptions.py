from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError
from django.http import Http404
from rest_framework import exceptions
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_handler

from common.exceptions import BusinessError, LimitExceeded


def error(status: int, code: str, message: str, details=None) -> Response:
    body = {"code": code, "message": message, "details": details or {}}
    return Response({"error": body}, status=status)


def exception_handler(exc, context) -> Response | None:
    """Every API error looks the same (docs/02 section 5)."""
    if isinstance(exc, LimitExceeded):
        return error(409, "limit_reached", str(exc))
    if isinstance(exc, BusinessError):
        return error(409, "conflict", str(exc))
    if isinstance(exc, IntegrityError):
        return error(409, "conflict", "That already exists.")
    if isinstance(exc, DjangoValidationError):
        exc = exceptions.ValidationError(exc.messages)
    response = drf_handler(exc, context)
    if response is None:
        return None
    if isinstance(exc, exceptions.ValidationError):
        details = exc.detail if isinstance(exc.detail, dict) else {"non_field_errors": exc.detail}
        wrapped = error(400, "validation_error", "Check the highlighted fields.", details)
    elif isinstance(exc, (Http404, exceptions.NotFound)):
        wrapped = error(404, "not_found", "Not found.")
    elif isinstance(exc, DjangoPermissionDenied):
        wrapped = error(403, "permission_denied", "You do not have permission to do this.")
    else:
        code = getattr(exc, "default_code", "error")
        detail = getattr(exc, "detail", "")
        code = getattr(detail, "code", code)
        wrapped = error(response.status_code, code, str(detail))
    for header, value in response.items():
        if header.lower() != "content-type":
            wrapped[header] = value
    return wrapped
