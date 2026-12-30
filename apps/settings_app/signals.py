from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from apps.catalog.models import Product, StockMovement
from apps.sales.models import Sale
from apps.tenants.models import Shop, Store
from .doc_services import invalidate_doc_cache
from .models import ShopSettings, ShopSubscription, StoreSettings, SubscriptionPlan
from .services import invalidate_alerts_for_shop


@receiver([post_save, post_delete], sender=SubscriptionPlan)
def _on_plan_changed(sender, **kwargs):
    SubscriptionPlan.invalidate_catalog_cache()


@receiver([post_save, post_delete], sender=StockMovement)
@receiver([post_save, post_delete], sender=Product)
@receiver([post_save, post_delete], sender=Sale)
def _on_alert_data_changed(sender, instance, **kwargs):
    invalidate_alerts_for_shop(getattr(instance, "shop_id", None))


@receiver(post_save, sender=ShopSettings)
@receiver(post_save, sender=ShopSubscription)
def _on_shop_config_changed(sender, instance, **kwargs):
    shop_id = getattr(instance, "shop_id", None)
    invalidate_alerts_for_shop(shop_id, force=True)
    if shop_id:
        invalidate_doc_cache(shop_id)


@receiver(post_save, sender=Shop)
def _on_shop_created(sender, instance, created, **kwargs):
    if created:
        invalidate_alerts_for_shop(instance.pk, force=True)
    else:
        invalidate_doc_cache(instance.pk)


@receiver([post_save, post_delete], sender=Store)
def _on_store_changed(sender, instance, **kwargs):
    if getattr(instance, "shop_id", None):
        invalidate_doc_cache(instance.shop_id, instance.pk)


@receiver(post_save, sender=StoreSettings)
def _on_store_settings_changed(sender, instance, **kwargs):
    store = getattr(instance, "store", None)
    if store and getattr(store, "shop_id", None):
        invalidate_doc_cache(store.shop_id, store.pk)
