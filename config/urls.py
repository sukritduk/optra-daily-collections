from django.contrib import admin
from django.urls import include, path
from django.views.generic import TemplateView

admin.site.site_header = "Optra Daily Collections: settings"
admin.site.site_title = "Optra Daily Collections"

urlpatterns = [
    path("settings/", admin.site.urls),
    path("accounts/", include("accounts.urls")),
    path("system/", include("automation.urls")),
    path("privacy/", TemplateView.as_view(template_name="privacy.html"), name="privacy"),
    path("terms/", TemplateView.as_view(template_name="terms.html"), name="terms"),
    path("", include("records.urls")),
]
