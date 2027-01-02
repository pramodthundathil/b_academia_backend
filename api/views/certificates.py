"""The academy designs its own certificate and score card."""

from math import isfinite

from rest_framework import serializers
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from api.serializers import IdMixin
from api.views.base import TenantViewSet
from certificates import layouts, selectors, services
from certificates.models import CertificateImage, PaperKind
from courses.files import link_for
from tenants.models import hex_colour

MANAGE = "certificate_template.manage"
MAX_ITEMS = 60
# Drawn by the app: web/src/lib/certificate.ts and borders.ts.
FONTS = (
    "poppins inter serif montserrat playfair cormorant cinzel merriweather vibes dancing pirata"
).split()
CASES = "none upper lower title sentence pascal camel".split()
BORDERS = (
    "none single double rounded rounded_double scoop deco beads floral wave key ribbon"
).split()


class Number(serializers.FloatField):
    def to_internal_value(self, data) -> float:
        value = super().to_internal_value(data)
        if not isfinite(value):
            self.fail("invalid")
        return round(value, 2)


class Colour(serializers.CharField):
    def __init__(self, **kwargs):
        super().__init__(validators=[hex_colour], **kwargs)


class ItemInput(serializers.Serializer):
    type = serializers.ChoiceField(["text", "image", "shape", "table"])
    x = Number(min_value=-300, max_value=300)
    y = Number(min_value=-300, max_value=300)
    w = Number(min_value=0.2, max_value=400)
    h = Number(min_value=0.2, max_value=400)


class TextInput(ItemInput):
    text = serializers.CharField(max_length=1000, allow_blank=True, trim_whitespace=False)
    size = Number(min_value=4, max_value=200)
    font = serializers.ChoiceField(FONTS)
    case = serializers.ChoiceField(CASES, default="none")
    bold = serializers.BooleanField()
    italic = serializers.BooleanField()
    align = serializers.ChoiceField(["left", "center", "right"])
    color = Colour()


class ImageInput(ItemInput):
    image = serializers.UUIDField()

    def validate_image(self, value) -> str:
        return str(value)


class ShapeInput(ItemInput):
    color = Colour()


class TableInput(ItemInput):
    """The marks on a score card."""

    size = Number(min_value=6, max_value=30)
    font = serializers.ChoiceField(FONTS)
    color = Colour()
    head_color = Colour()
    columns = serializers.ListField(
        child=serializers.ChoiceField(layouts.TABLE_COLUMNS), max_length=len(layouts.TABLE_COLUMNS)
    )

    def validate_columns(self, value) -> list[str]:
        return [c for c in layouts.TABLE_COLUMNS if c in value]


ITEMS = {"text": TextInput, "image": ImageInput, "shape": ShapeInput, "table": TableInput}


class AnyItem(serializers.Field):
    def to_internal_value(self, data) -> dict:
        kind = data.get("type") if isinstance(data, dict) else None
        s = ITEMS.get(kind if isinstance(kind, str) else None, ItemInput)(data=data)
        s.is_valid(raise_exception=True)
        return dict(s.validated_data)


class LayoutInput(serializers.Serializer):
    page = serializers.ChoiceField(list(layouts.PAGES))
    background = Colour()
    border = serializers.ChoiceField(BORDERS)
    border_color = Colour()
    border_accent = Colour(required=False)
    items = serializers.ListField(child=AnyItem(), max_length=MAX_ITEMS)


class KindInput(serializers.Serializer):
    kind = serializers.ChoiceField(PaperKind.choices, default=PaperKind.CERTIFICATE)


def kind_in(params) -> str:
    """?kind=, or `kind` in what was sent. A certificate when left out."""
    s = KindInput(data=params)
    s.is_valid(raise_exception=True)
    return s.validated_data["kind"]


class DesignView(APIView):
    required = {"get": MANAGE, "put": MANAGE}

    def get(self, request):
        kind = kind_in(request.query_params)
        design = selectors.current_design(kind)
        look = selectors.printed(design, request.academy, request.membership, kind)
        color = request.academy.branding.primary_color
        return Response({**look, "starters": layouts.starters(color, kind)})

    def put(self, request):
        kind = kind_in(request.query_params)
        s = LayoutInput(data=request.data)
        s.is_valid(raise_exception=True)
        services.save_design(
            request.academy, actor=request.user, layout=dict(s.validated_data), kind=kind
        )
        return Response(status=204)


class ImageInputForm(serializers.Serializer):
    kind = serializers.ChoiceField(CertificateImage.Kind.choices)
    file = serializers.FileField()


class ImageSerializer(IdMixin, serializers.ModelSerializer):
    link = serializers.SerializerMethodField()

    class Meta:
        model = CertificateImage
        fields = ["id", "kind", "file_name", "link"]

    def get_link(self, image) -> str:
        return link_for(image, self.context["membership"])


class ImageViewSet(TenantViewSet):
    required = {"list": MANAGE, "create": MANAGE, "destroy": MANAGE}
    filters = {"kind": "kind"}
    parser_classes = [MultiPartParser]

    def get_queryset(self):
        return selectors.images().select_related("academy")

    def _out(self, items, **kwargs):
        context = {"membership": self.request.membership}
        return ImageSerializer(items, context=context, **kwargs).data

    def list(self, request):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(self._out(page, many=True))

    def create(self, request):
        data = self.valid(ImageInputForm)
        image = services.add_image(request.academy, kind=data["kind"], upload=data["file"])
        return Response(self._out(image), status=201)

    def destroy(self, request, public_id):
        services.remove_image(self.get_object())
        return Response(status=204)
