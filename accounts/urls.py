from django.urls import path

from . import views

app_name = "accounts"

urlpatterns = [
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("two-step/", views.two_step, name="two_step"),
    path("two-step/setup/", views.two_step_setup, name="two_step_setup"),
    path("two-step/backup-codes/", views.backup_codes, name="backup_codes"),
    path("two-step/backup-codes/new/", views.regenerate_backup_codes, name="regenerate_backup_codes"),
    path("password/", views.password_change, name="password_change"),
    path("me/", views.account, name="account"),
]
