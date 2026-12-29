from django.shortcuts import get_object_or_404
from rest_framework.response import Response
from rest_framework.views import APIView

from api.live_serializers import NotificationSerializer
from api.pagination import DefaultPagination
from api.permissions import ANY_MEMBER
from notifications import services
from notifications.models import Notification


class NotificationListView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request):
        qs = Notification.objects.filter(recipient=request.membership).select_related("live_class")
        if request.query_params.get("unread") == "1":
            qs = qs.filter(read_at__isnull=True)
        unread_count = Notification.objects.filter(
            recipient=request.membership, read_at__isnull=True
        ).count()
        pages = DefaultPagination()
        page = pages.paginate_queryset(qs, request, view=self)
        data = pages.get_paginated_response(NotificationSerializer(page, many=True).data)
        data.data["unread_count"] = unread_count
        return data


class NotificationReadView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request, notification_id):
        n = get_object_or_404(
            Notification.objects.filter(recipient=request.membership), public_id=notification_id
        )
        services.mark_read(n)
        return Response(NotificationSerializer(n).data)


class NotificationReadAllView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request):
        updated = services.mark_all_read(request.membership)
        return Response({"marked": updated})
