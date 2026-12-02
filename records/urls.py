from django.urls import path

from . import views

app_name = "records"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("entry/", views.entry_start, name="entry_start"),
    path("entry/<int:clinic_id>/<str:day>/", views.entry_new, name="entry_new"),
    path("entries/", views.entry_list, name="entry_list"),
    path("entries/<int:pk>/", views.entry_detail, name="entry_detail"),
    path("files/<int:pk>/", views.attachment_file, name="attachment_file"),
    path("api/check-duplicate/", views.check_duplicate, name="check_duplicate"),
]
