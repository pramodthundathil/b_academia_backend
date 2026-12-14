from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.utils import timezone

from accounting.models import Account
from common.dates import add_months
from common.exceptions import BusinessError
from tenants import services
from tenants.models import AcademySubscription, PlatformInvoice, PlatformPlan


@contextmanager
def freeze(moment):
    with patch("django.utils.timezone.now", return_value=moment):
        yield


def shift_trial(academy, **delta):
    AcademySubscription.objects.filter(academy=academy).update(
        trial_ends_at=timezone.now() + timedelta(**delta)
    )


def reload(academy):
    return type(academy).objects.select_related("subscription__plan", "owner").get(pk=academy.pk)


def settle(invoice, admin):
    return services.mark_invoice_paid(
        invoice,
        actor=admin,
        account=Account.objects.get(name="Bank"),
        paid_on=timezone.localdate(),
        reference="UPI-1",
    )


def pay(academy, admin):
    return settle(services.issue_invoice(reload(academy), actor=admin), admin)


def start_paid(academy, admin):
    """Pay after the trial has ended, so the plan starts at once."""
    shift_trial(academy, hours=-1)
    return pay(academy, admin)


def set_period_end(academy, **delta):
    AcademySubscription.objects.filter(academy=academy).update(
        current_period_end=timezone.now() + timedelta(**delta)
    )


def test_trial_expiry_suspends_once(academy):
    shift_trial(academy, hours=-1)
    assert services.run_lifecycle()["trial_expired"] == 1
    a = reload(academy)
    assert (a.status, a.suspended_by, a.subscription.status) == ("suspended", "billing", "expired")
    assert services.run_lifecycle()["trial_expired"] == 0


def test_trial_reminder_sent_once_per_threshold(academy, django_capture_on_commit_callbacks):
    mail.outbox.clear()
    for days, expected in [(6, 1), (6, 1), (2, 2), (2, 2)]:
        shift_trial(academy, days=days, hours=1)
        # same calendar end date for repeats, so the second run must not send again
        with django_capture_on_commit_callbacks(execute=True):
            services.run_lifecycle()
        assert len(mail.outbox) == expected


def test_extend_expired_trial_restores_access(academy, admin):
    shift_trial(academy, days=-3)
    services.run_lifecycle()
    services.extend_trial(reload(academy), 10, actor=admin, reason="goodwill")
    a = reload(academy)
    assert a.status == "trial" and a.subscription.trial_days_left == 10


def test_paying_during_trial_starts_the_plan_after_it(academy, admin):
    invoice = pay(academy, admin)
    a = reload(academy)
    trial_end = a.subscription.trial_ends_at
    assert a.status == "trial" and a.subscription.is_paid_ahead
    assert invoice.period_start == trial_end
    assert services.run_lifecycle() == {
        "reminded": 0, "trial_expired": 0, "activated": 0, "renewed": 0, "suspended": 0,
    }  # fmt: skip
    with pytest.raises(BusinessError):
        settle(invoice, admin)
    with pytest.raises(BusinessError):
        services.extend_trial(a, 5, actor=admin, reason="no")
    with freeze(trial_end + timedelta(minutes=1)):
        assert services.run_lifecycle()["activated"] == 1
        assert services.run_lifecycle()["activated"] == 0
        a = reload(academy)
        assert (a.status, a.subscription.status) == ("active", "active")
        assert a.subscription.current_period_end == invoice.period_end
    with freeze(invoice.period_end + timedelta(minutes=1)):
        assert services.run_lifecycle()["renewed"] == 1


def test_paying_twice_during_trial_adds_both_periods(academy, admin):
    first = pay(academy, admin)
    second = pay(academy, admin)
    sub = reload(academy).subscription
    assert second.period_start == first.period_end
    assert sub.current_period_start == first.period_start
    assert sub.current_period_end == second.period_end


def test_unpaid_invoice_does_not_start_the_plan(academy, admin):
    services.issue_invoice(reload(academy), actor=admin)
    shift_trial(academy, hours=-1)
    assert services.run_lifecycle()["trial_expired"] == 1


def test_payment_reactivates_billing_suspension(academy, admin):
    shift_trial(academy, days=-1)
    services.run_lifecycle()
    with pytest.raises(BusinessError):
        services.reactivate_academy(reload(academy), actor=admin, reason="x")
    pay(academy, admin)
    assert reload(academy).status == "active"


def test_payment_does_not_lift_admin_suspension(academy, admin):
    services.suspend_academy(reload(academy), actor=admin, reason="abuse")
    start_paid(academy, admin)
    assert reload(academy).status == "suspended"
    services.reactivate_academy(reload(academy), actor=admin, reason="resolved")
    assert reload(academy).status == "active"


def test_renewal_grace_then_suspension(academy, admin):
    start_paid(academy, admin)
    set_period_end(academy, hours=-1)
    services.run_lifecycle()
    services.run_lifecycle()
    assert reload(academy).subscription.status == "past_due"
    assert reload(academy).status == "active"  # still inside the 7 days
    assert PlatformInvoice.objects.filter(academy=academy, status="pending").count() == 1
    set_period_end(academy, days=-8)
    assert services.run_lifecycle()["suspended"] == 1
    assert reload(academy).status == "suspended"


def test_renewal_payment_continues_period(academy, admin):
    start_paid(academy, admin)
    set_period_end(academy, hours=-5)
    end = reload(academy).subscription.current_period_end
    services.run_lifecycle()
    invoice = PlatformInvoice.objects.get(status="pending")
    assert settle(invoice, admin).period_start == end


def test_downgrade_below_usage_is_blocked(academy, admin):
    from home_auth.models import User
    from rbac.models import Membership, Role

    small = PlatformPlan.objects.get(code="starter")
    PlatformPlan.objects.filter(pk=small.pk).update(max_trainers=0)
    small.refresh_from_db()
    role = Role.objects.all_tenants().get(academy=academy, base_type="trainer")
    user = User.objects.create_user("t@example.com", full_name="T")
    Membership.objects.create(academy=academy, user=user, role=role)
    with pytest.raises(BusinessError, match="above"):
        services.change_plan(reload(academy), small.prices.first(), actor=admin, reason="x")


def test_cancel_voids_open_invoice(academy, admin):
    services.issue_invoice(reload(academy), actor=admin)
    with pytest.raises(BusinessError):
        services.cancel_academy(reload(academy), actor=admin, reason="trial first")
    services.suspend_academy(reload(academy), actor=admin, reason="x")
    services.cancel_academy(reload(academy), actor=admin, reason="left")
    assert PlatformInvoice.objects.get().status == "void"
    assert services.run_lifecycle() == {
        "reminded": 0,
        "trial_expired": 0,
        "activated": 0,
        "renewed": 0,
        "suspended": 0,
    }


def test_month_end_billing():
    from datetime import UTC, datetime

    jan31 = datetime(2027, 1, 31, tzinfo=UTC)
    assert add_months(jan31, 1).day == 28
    assert add_months(datetime(2028, 2, 29, tzinfo=UTC), 12).day == 28
