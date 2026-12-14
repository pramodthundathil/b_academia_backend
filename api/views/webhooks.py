import json

from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from tenants import payments, razorpay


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
