from django.contrib import admin
from django.urls import include, path

from routing import views

urlpatterns = [
    path("", views.map_page, name="map"),
    path("admin/", admin.site.urls),
    path("api/", include("routing.urls")),
]
