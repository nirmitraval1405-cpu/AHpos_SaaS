from django.contrib import admin
from .models import (
    BackupExportLog,
    BillingInvoice,
    LoginHistory,
    ShopSettings,
    ShopSubscription,
    StoreSettings,
    SubscriptionPlan,
    SupportTicket,
    UserSession,
)

admin.site.register([
    ShopSettings,
    UserSession,
    LoginHistory,
    SubscriptionPlan,
    ShopSubscription,
    BillingInvoice,
    BackupExportLog,
    SupportTicket,
])
