from django.urls import path
from . import store_views

urlpatterns = [
    path("", store_views.store_settings_index, name="store_settings"),
    path("branches/", store_views.store_branches, name="store_branches"),
    path("section/<slug:section>/", store_views.store_settings_index, name="store_settings_section"),
    path("api/store/switch/", store_views.store_switch, name="store_switch"),
    path("api/store/create/", store_views.store_create, name="store_create"),
    path("api/section/<slug:section>/", store_views.store_save_section, name="store_save_section"),
    path("api/section/<slug:section>/reset/", store_views.store_reset_section, name="store_reset_section"),
]
