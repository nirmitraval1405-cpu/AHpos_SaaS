from django.contrib.auth.models import AbstractUser
from django.db import models

class User(AbstractUser):
    class Role(models.TextChoices):
        OWNER = "owner", "Owner"
        MANAGER = "manager", "Manager"
        CASHIER = "cashier", "Cashier"

    shop = models.ForeignKey("tenants.Shop", null=True, blank=True,
                             on_delete=models.CASCADE, related_name="users")
    role = models.CharField(max_length=10, choices=Role.choices, default=Role.CASHIER)

    @property
    def initials(self):
        parts = (self.get_full_name() or self.username).split()
        return (parts[0][0] + (parts[-1][0] if len(parts) > 1 else "")).upper()