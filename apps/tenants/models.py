from django.db import models


class Shop(models.Model):
    name = models.CharField(max_length=150)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    gst_no = models.CharField(max_length=15, blank=True)
    address = models.TextField(blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspension_reason = models.CharField(max_length=255, blank=True)
    last_active_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

    def includes_legacy(self) -> bool:
        if self.is_main:
            return True
        return not Store.objects.filter(shop_id=self.shop_id, is_main=True).exists()

    @classmethod
    def scoped_q(cls, store, prefix: str = "") -> models.Q:
        if store is None:
            return models.Q()
        key = f"{prefix}store"
        if store.includes_legacy():
            return models.Q(**{key: store}) | models.Q(**{f"{key}__isnull": True})
        return models.Q(**{key: store})


class Store(models.Model):
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="stores")
    name = models.CharField(max_length=150)
    code = models.CharField(max_length=30, blank=True)
    is_main = models.BooleanField(default=False)
    description = models.TextField(blank=True)
    logo = models.FileField(upload_to="store_logos/", blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    alt_phone = models.CharField(max_length=20, blank=True)
    address = models.TextField(blank=True)
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=100, blank=True, default="India")
    pin_code = models.CharField(max_length=15, blank=True)
    gst_no = models.CharField(max_length=15, blank=True)
    business_type = models.CharField(max_length=60, blank=True, default="Retail")
    registration_no = models.CharField(max_length=60, blank=True)
    website = models.URLField(blank=True)
    opening_date = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-is_main", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["shop", "code"],
                condition=~models.Q(code=""),
                name="unique_store_code_per_shop",
            )
        ]

    def __str__(self):
        return self.name

    def includes_legacy(self) -> bool:
        if self.is_main:
            return True
        return not Store.objects.filter(shop_id=self.shop_id, is_main=True).exists()

    @classmethod
    def scoped_q(cls, store, prefix: str = "") -> models.Q:
        if store is None:
            return models.Q()
        key = f"{prefix}store"
        if store.includes_legacy():
            return models.Q(**{key: store}) | models.Q(**{f"{key}__isnull": True})
        return models.Q(**{key: store})

    @classmethod
    def for_shop(cls, shop, store_id=None):
        if store_id:
            chosen = cls.objects.filter(shop=shop, pk=store_id, is_active=True).first()
            if chosen:
                return chosen
        existing = cls.objects.filter(shop=shop, is_active=True).order_by("-is_main", "id").first()
        if existing:
            return existing
        return cls.objects.create(
            shop=shop,
            name="Main Branch",
            code="MAIN",
            is_main=True,
            email=shop.email,
            phone=shop.phone,
            gst_no=shop.gst_no,
            address=shop.address,
        )
