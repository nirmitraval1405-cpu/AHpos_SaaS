from django.db import models

class TenantModel(models.Model):
    shop = models.ForeignKey("tenants.Shop", on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True