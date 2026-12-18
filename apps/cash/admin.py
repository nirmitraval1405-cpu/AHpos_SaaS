from django.contrib import admin
from .models import CashAuditLog, CashDenomination, CashMovement, CashShift, ShiftClosing

admin.site.register([CashShift, CashMovement, ShiftClosing, CashDenomination, CashAuditLog])
