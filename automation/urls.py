from django.urls import path

from . import views

app_name = "automation"

urlpatterns = [
    path("", views.system, name="system"),
    path("action/", views.system_action, name="system_action"),
    path("drive/connect/", views.drive_connect, name="drive_connect"),
    path("drive/callback/", views.drive_callback, name="drive_callback"),
    path("telegram/", views.telegram_link, name="telegram_link"),
]
