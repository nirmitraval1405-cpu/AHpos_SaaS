from django.urls import path
from . import views

urlpatterns = [
    path("", views.settings_index, name="settings"),
    path("users/", views.settings_index, {"section": "users"}, name="settings_users"),
    path("section/<slug:section>/", views.settings_index, name="settings_section"),
    path("api/general/", views.save_general, name="settings_save_general"),
    path("api/account/", views.save_account, name="settings_save_account"),
    path("api/password/", views.change_password, name="settings_change_password"),
    path("api/notifications/", views.save_notifications, name="settings_save_notifications"),
    path("api/integrations/", views.save_integrations, name="settings_save_integrations"),
    path("api/integrations/rotate/", views.rotate_integration_keys, name="settings_rotate_keys"),
    path("api/users/", views.manage_staff_user, name="settings_manage_user"),
    path("api/security/", views.manage_security, name="settings_security"),
    path("api/billing/", views.update_subscription, name="settings_billing"),
    path("billing/invoice/<int:pk>/", views.billing_invoice_view, name="settings_invoice"),
    path("backup/export/<slug:kind>/", views.export_backup, name="settings_export"),
    path("backup/restore/", views.restore_backup, name="settings_restore"),
    path("api/support/", views.submit_support_ticket, name="settings_support"),
]
