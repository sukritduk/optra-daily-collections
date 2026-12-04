from django.urls import path

from . import manage_views, therapist_views, views

app_name = "records"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("entry/", views.entry_start, name="entry_start"),
    path("entry/<int:clinic_id>/<str:day>/", views.entry_new, name="entry_new"),
    path("entries/", views.entry_list, name="entry_list"),
    path("entries/<int:pk>/", views.entry_detail, name="entry_detail"),
    path("files/<int:pk>/", views.attachment_file, name="attachment_file"),
    path("api/check-duplicate/", views.check_duplicate, name="check_duplicate"),
    path("entries/<int:pk>/edit/", manage_views.entry_edit, name="entry_edit"),
    path("entries/<int:pk>/delete/", manage_views.entry_delete, name="entry_delete"),
    path("entries/<int:pk>/check/", manage_views.entry_check, name="entry_check"),
    path("entries/unchecked/", manage_views.unchecked, name="unchecked"),
    path("therapist-reports/<int:pk>/unlock/", manage_views.therapist_day_unlock, name="therapist_day_unlock"),
    path("therapists/", manage_views.therapist_list, name="therapists"),
    path("reports/therapists/", manage_views.therapist_report, name="report_therapists"),
    path("reports/leave/", manage_views.leave_report, name="report_leave"),
    path("export/", manage_views.export, name="export"),
    path("my-day/", therapist_views.therapist_home, name="therapist_home"),
    path("my-day/send/", therapist_views.therapist_submit, name="therapist_submit"),
]
