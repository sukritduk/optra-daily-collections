from django.urls import path

from . import views

app_name = "expenses"

urlpatterns = [
    path("", views.index, name="index"),
    path("new/", views.new, name="new"),
    path("<int:pk>/edit/", views.edit, name="edit"),
    path("<int:pk>/delete/", views.delete, name="delete"),
    path("bills/<int:pk>/", views.bill, name="bill"),
    path("bills.zip", views.bills_zip, name="bills_zip"),
]
