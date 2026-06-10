from django.urls import path

from routing import views

urlpatterns = [
    path("fuel-route/", views.fuel_route, name="fuel-route"),
]
