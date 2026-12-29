import json

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from enrollments import payments as student_payments
from live import native
from liveclass import recordings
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


@csrf_exempt  # proved by the signature our own realtime service adds
@require_POST
def live_recheck(request):
    if not native.signature_ok(request):
        return HttpResponse(status=403)
    try:
        room, members = native.parse_recheck(request.body)
    except ValueError:
        return HttpResponse(status=400)
    return JsonResponse(native.recheck(room, members))


@csrf_exempt  # proved by the signature our own realtime service adds
@require_POST
def live_events(request):
    if not native.signature_ok(request):
        return HttpResponse(status=403)
    try:
        events = native.parse_events(request.body)
    except ValueError:
        return HttpResponse(status=400)
    native.keep_events(events)
    return JsonResponse({})


@csrf_exempt  # proved by the signature our own recorder adds
@require_POST
def live_recording(request, recording_id, step):
    if not native.signature_ok(request):
        return HttpResponse(status=403)
    handle = recordings.STEPS.get(step)
    if handle is None:
        return HttpResponse(status=404)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError
        return _to_recorder(handle, recording_id, data)
    except (KeyError, TypeError, ValueError):
        return HttpResponse(status=400)


@csrf_exempt  # proved by the signature our own recorder adds
@require_POST
def live_recording_piece(request, recording_id, offset):
    if not native.signature_ok(request):
        return HttpResponse(status=403)
    return _to_recorder(recordings.take_piece, recording_id, offset, request.body)


def _to_recorder(handle, *args):
    """404: this recording does not exist. 400: do not try again."""
    try:
        return JsonResponse(handle(*args))
    except recordings.Unknown:
        return HttpResponse(status=404)
    except recordings.Refused:
        return HttpResponse(status=400)
