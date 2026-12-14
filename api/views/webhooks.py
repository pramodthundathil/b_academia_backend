import json

from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from enrollments import payments as student_payments
from tenants import payments, razorpay
from tenants.models import Academy


@csrf_exempt  # proved by Razorpay's signature instead
@require_POST
def razorpay_webhook(request):
    if not razorpay.webhook_signature_ok(
        request.body, request.headers.get("X-Razorpay-Signature", "")
    ):
        return HttpResponse(status=400)
    event = json.loads(request.body)
    if event.get("event") in ("payment.captured", "order.paid"):
        payments.settle_from_webhook(event["payload"]["payment"]["entity"])
    return HttpResponse(status=200)


@csrf_exempt  # proved by the academy's Razorpay webhook signature instead
@require_POST
def academy_razorpay_webhook(request, academy_id):
    academy = Academy.objects.filter(public_id=academy_id).first()
    if academy is None or not razorpay.webhook_signature_ok(
        request.body,
        request.headers.get("X-Razorpay-Signature", ""),
        webhook_secret=academy.razorpay_webhook_secret,
    ):
        return HttpResponse(status=400)
    event = json.loads(request.body)
    if event.get("event") in ("payment.captured", "order.paid"):
        student_payments.settle_from_webhook(academy, event["payload"]["payment"]["entity"])
    return HttpResponse(status=200)
