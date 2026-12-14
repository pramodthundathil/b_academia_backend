from django.db.models import Q
from rest_framework.viewsets import GenericViewSet


class TenantViewSet(GenericViewSet):
    """Base for academy data. `required` maps each action to a permission."""

    lookup_field = "public_id"
    lookup_value_regex = "[0-9a-f-]{36}"
    required: dict[str, str] = {}
    search: list[str] = []  # fields matched by ?search=
    filters: dict[str, str] = {}  # ?name= -> model field
    sortable: dict[str, str] = {}  # ?ordering= -> model field

    def filter_queryset(self, queryset):
        params = self.request.query_params
        text = params.get("search", "").strip()[:100]
        if text and self.search:
            match = Q()
            for field in self.search:
                match |= Q(**{f"{field}__icontains": text})
            queryset = queryset.filter(match)
        for name, field in self.filters.items():
            if value := params.get(name):
                queryset = queryset.filter(**{field: value})
        ordering = params.get("ordering", "")
        if field := self.sortable.get(ordering.lstrip("-")):
            queryset = queryset.order_by(f"-{field}" if ordering[:1] == "-" else field, "-id")
        return queryset

    def paginated(self, queryset, serializer):
        page = self.paginate_queryset(queryset)
        return self.get_paginated_response(serializer(page, many=True).data)

    def valid(self, serializer, **kwargs) -> dict:
        s = serializer(data=self.request.data, **kwargs)
        s.is_valid(raise_exception=True)
        return s.validated_data
