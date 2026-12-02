from django.contrib import admin
from django.urls import include, path

admin.site.site_header = "Optra Daily Collections: settings"
admin.site.site_title = "Optra Daily Collections"

urlpatterns = [
    path("settings/", admin.site.urls),
    path("accounts/", include("accounts.urls")),
    path("system/", include("automation.urls")),
    path("", include("records.urls")),
]
