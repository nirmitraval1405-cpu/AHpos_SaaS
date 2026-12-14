from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from apps.tenants.models import Shop
from .models import User

admin.site.register(Shop)

@admin.register(User)
class AppUserAdmin(UserAdmin):
    fieldsets = UserAdmin.fieldsets + (("Shop", {"fields": ("shop", "role")}),)