from django.contrib import admin
from .models import Category, Product, StockMovement

admin.site.register([Category, Product, StockMovement])