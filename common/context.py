"""Per-request / per-task context: the current academy and who is calling."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_academy_id: ContextVar[int | None] = ContextVar("academy_id", default=None)
_request_meta: ContextVar[dict | None] = ContextVar("request_meta", default=None)


def current_academy_id() -> int | None:
    return _academy_id.get()


@contextmanager
def tenant_context(academy_id: int) -> Iterator[None]:
    token = _academy_id.set(academy_id)
    try:
        yield
    finally:
        _academy_id.reset(token)


def request_meta() -> dict:
    return _request_meta.get() or {}


@contextmanager
def request_meta_context(ip: str | None, user_agent: str) -> Iterator[None]:
    token = _request_meta.set({"ip": ip, "user_agent": user_agent})
    try:
        yield
    finally:
        _request_meta.reset(token)


def set_current_academy(academy_id: int) -> None:
    """Used by API authentication. TenantContextMiddleware clears it after the request."""
    _academy_id.set(academy_id)


@contextmanager
def clean_tenant_context() -> Iterator[None]:
    token = _academy_id.set(None)
    try:
        yield
    finally:
        _academy_id.reset(token)
