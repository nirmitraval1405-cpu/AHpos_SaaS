from django.urls import path
from . import ops_views, views

app_name = "platform"

urlpatterns = [
    path("login/", views.platform_login, name="login"),
    path("logout/", views.platform_logout, name="logout"),
    path("", views.overview, name="overview"),
    path("search/", views.platform_search, name="search"),

    # Tenants
    path("tenants/", views.tenant_list, name="tenants"),
    path("tenants/<int:pk>/", views.tenant_detail, name="tenant_detail"),
    path("tenants/<int:pk>/edit/", views.tenant_edit, name="tenant_edit"),
    path("tenants/<int:pk>/suspend/", views.tenant_suspend, name="tenant_suspend"),
    path("tenants/<int:pk>/reactivate/", views.tenant_reactivate, name="tenant_reactivate"),
    path("tenants/<int:pk>/delete/", views.tenant_delete, name="tenant_delete"),

    # Subscriptions, Overrides, Trials & Plans
    path("subscriptions/", views.subscription_list, name="subscriptions"),
    path("tenants/<int:pk>/override/", views.tenant_override_save, name="tenant_override_save"),
    path("tenants/<int:pk>/languages/", views.tenant_language_access, name="tenant_language_access"),
    path("overrides/<int:pk>/revoke/", views.override_revoke, name="override_revoke"),
    path("tenants/<int:pk>/trial/", views.tenant_trial_action, name="tenant_trial_action"),
    path("plans/", views.plan_list, name="plans"),
    path("plans/save/", views.plan_save, name="plan_save"),
    path("plans/<int:pk>/toggle/", views.plan_toggle, name="plan_toggle"),

    # Revenue & Billing
    path("revenue/", views.revenue_dashboard, name="revenue"),
    path("invoices/<int:pk>/status/", views.invoice_status_update, name="invoice_status_update"),

    # Support & Impersonation
    path("support/", ops_views.support_access, name="support"),
    path("support/impersonate/<int:pk>/", ops_views.impersonate_tenant, name="impersonate_tenant"),
    path("support/exit/", ops_views.exit_impersonation_view, name="exit_impersonation"),
    path("support/tickets/<int:pk>/resolve/", ops_views.support_ticket_resolve, name="ticket_resolve"),

    # Monitoring, Webhooks, Audit & Platform Settings
    path("errors/", ops_views.error_list, name="errors"),
    path("errors/bulk/", ops_views.error_bulk_action, name="error_bulk_action"),
    path("errors/<int:pk>/", ops_views.error_detail, name="error_detail"),
    path("errors/<int:pk>/resolve/", ops_views.error_resolve, name="error_resolve"),
    path("webhooks/", ops_views.webhook_list, name="webhooks"),
    path("webhooks/<int:pk>/", ops_views.webhook_detail, name="webhook_detail"),
    path("webhooks/<int:pk>/retry/", ops_views.webhook_retry, name="webhook_retry"),
    path("audit/", ops_views.audit_logs, name="audit"),
    path("settings/", ops_views.platform_settings, name="settings"),
]
