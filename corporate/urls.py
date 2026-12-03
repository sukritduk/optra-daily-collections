from django.urls import path

from . import views

app_name = "corporate"

urlpatterns = [
    path("", views.index, name="index"),
    path("manage/", views.manage, name="manage"),
    path("send/", views.physio_send, name="physio_send"),
    path("<int:pk>/", views.detail, name="detail"),
    path("<int:pk>/settings/", views.corporate_settings, name="settings"),
    path("<int:pk>/delete/", views.corporate_delete, name="delete"),
    path("<int:pk>/log/new/", views.log_new, name="log_new"),
    path("log/<int:pk>/edit/", views.log_edit, name="log_edit"),
    path("log/<int:pk>/delete/", views.log_delete, name="log_delete"),
]
