from django.db.models import Count, Q
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet


class TenantViewSet(GenericViewSet):
    """Base for academy data. `required` maps each action to a permission."""

    lookup_field = "public_id"
    lookup_value_regex = "[0-9a-f-]{36}"
    required: dict[str, str | tuple[str, ...]] = {}
    search: list[str] = []  # fields matched by ?search=
    filters: dict[str, str] = {}  # ?name= -> model field
    sortable: dict[str, str] = {}  # ?ordering= -> model field
    by_subject: list = []  # the order that keeps each subject together, for ?group=subject

    def states(self) -> dict[str, Q]:
        """What ?show= can ask for. `summary` counts each of them."""
        return {}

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
        wanted = self.states().get(params.get("show", ""))
        if wanted is not None and self.action != "summary":
            queryset = queryset.filter(wanted)
        order = []
        ordering = params.get("ordering", "")
        if field := self.sortable.get(ordering.lstrip("-")):
            order = [f"-{field}" if ordering[:1] == "-" else field, "-id"]
        if params.get("group") == "subject" and self.by_subject:
            usual = queryset.query.order_by or queryset.model._meta.ordering
            order = [*self.by_subject, *(order or usual)]
        return queryset.order_by(*order) if order else queryset

    def paginated(self, queryset, serializer):
        page = self.paginate_queryset(queryset)
        context = {"membership": self.request.membership}
        return self.get_paginated_response(serializer(page, many=True, context=context).data)

    def valid(self, serializer, **kwargs) -> dict:
        s = serializer(data=self.request.data, **kwargs)
        s.is_valid(raise_exception=True)
        return s.validated_data


class SummaryMixin:
    """GET summary/: the numbers above a list. They follow its search and filters, except ?show=."""

    def rows_to_count(self):
        """The rows of the list, without what is only for showing them."""
        return self.get_queryset()

    @action(detail=False, methods=["get"])
    def summary(self, request):
        rows = self.filter_queryset(self.rows_to_count()).order_by()
        counts = {name: Count("pk", filter=match) for name, match in self.states().items()}
        return Response(rows.aggregate(total=Count("pk"), **counts))
