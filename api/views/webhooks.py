import hmac
import json

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from crm import meta, meta_leads, whatsapp, whatsapp_api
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


@csrf_exempt  # proved by Meta's signature instead
def meta_webhook(request):
    """GET: Meta checks that this address is ours. POST: new leads from Facebook and Instagram."""
    if not meta.is_ready():
        return HttpResponse(status=404)
    if request.method == "GET":
        return _meta_handshake(request, settings.META_VERIFY_TOKEN)
    if request.method != "POST":
        return HttpResponse(status=405)
    if not meta.signature_ok(request.body, request.headers.get("X-Hub-Signature-256", "")):
        return HttpResponse(status=403)
    try:
        found = meta.new_leads(request.body)
    except (AttributeError, KeyError, TypeError, ValueError):
        return HttpResponse(status=400)
    if found:
        meta_leads.note_new(found)
    return HttpResponse(status=200)


def _meta_handshake(request, verify_token: str) -> HttpResponse:
    given = request.GET.get("hub.verify_token", "")
    if not hmac.compare_digest(given.encode(), verify_token.encode()):
        return HttpResponse(status=403)
    return HttpResponse(request.GET.get("hub.challenge", ""), content_type="text/plain")


@csrf_exempt  # proved by the signature of the academy's own Meta app instead
def whatsapp_webhook(request, token):
    """Messages to one academy's WhatsApp number, and what became of those it sent."""
    account = whatsapp.account_for(token)
    if account is None:
        return HttpResponse(status=404)
    if request.method == "GET":
        return _meta_handshake(request, account.verify_token)
    if request.method != "POST":
        return HttpResponse(status=405)
    signature = request.headers.get("X-Hub-Signature-256", "")
    if not whatsapp_api.signature_ok(request.body, signature, account.app_secret):
        return HttpResponse(status=403)
    try:
        whatsapp.take(account, json.loads(request.body))
    except (AttributeError, KeyError, TypeError, ValueError):
        return HttpResponse(status=400)
    return HttpResponse(status=200)
