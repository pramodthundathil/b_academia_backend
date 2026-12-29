import pytest
from django.http import HttpResponse

from common.middleware import VisitorAddressMiddleware


@pytest.mark.parametrize(
    ("forwarded", "seen"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("1.2.3.4, 203.0.113.7", "203.0.113.7"),  # the first one was invented by the visitor
        ("2001:db8::1", "2001:db8::1"),
        ("not-an-address", "127.0.0.1"),
        (None, "127.0.0.1"),
    ],
)
def test_the_visitors_address_comes_from_our_proxy(rf, forwarded, seen):
    headers = {"X-Forwarded-For": forwarded} if forwarded else {}
    request = rf.get("/", headers=headers, REMOTE_ADDR="127.0.0.1")
    VisitorAddressMiddleware(lambda r: HttpResponse())(request)
    assert request.META["REMOTE_ADDR"] == seen
