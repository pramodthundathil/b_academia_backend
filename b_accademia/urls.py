from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

from adminpanel.views.system import health

urlpatterns = [
    path("health/", health, name="health"),
    path("admin/", admin.site.urls),  # developers only
    path("api/v1/", include("api.urls")),
    path("panel/", include("adminpanel.urls")),
    path("", include("home_auth.urls")),
]
handler403 = "adminpanel.views.system.error_403"
handler404 = "adminpanel.views.system.error_404"
handler500 = "adminpanel.views.system.error_500"

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
