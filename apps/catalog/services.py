from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Count, F, Q
from django.utils import timezone

from apps.accounts.models import User
from apps.gst.models import SalesReturnItem
from apps.purchases.models import PurchaseItem, PurchaseReturnItem
from apps.sales.models import SaleItem
from apps.settings_app.permissions import PlanLimitError, check_plan_limit
from apps.tenants.models import Store
from .models import Brand, Category, Product, ProductAuditLog, StockMovement, StockTransferItem

ZERO = Decimal("0.00")


class CatalogError(Exception):
    pass


def log_product_activity(
    shop,
    *,
    product: Product | None = None,
    product_name: str = "",
    product_sku: str = "",
    actor: User | None = None,
    store: Store | None = None,
    action: str,
    summary: str,
    details: dict | None = None,
) -> ProductAuditLog:
    return ProductAuditLog.objects.create(
        shop=shop,
        store=store or (product.store if product else None),
        product=product,
        product_name=(product.name if product else product_name)[:150],
        product_sku=(product.sku if product else product_sku)[:50],
        actor=actor,
        action=action[:40],
        summary=summary[:255],
        details=details or {},
    )


# --- Category / Group Management ---
def build_category_tree(shop, *, include_hidden: bool = True, store: Store | None = None, q: str = "") -> list[dict]:
    """Return nested category tree annotated with direct and recursive product counts in 2 queries."""
    cats = list(Category.objects.filter(shop=shop).order_by("sort_order", "name", "id"))
    prod_qs = Product.objects.filter(shop=shop, is_deleted=False)
    if store is not None:
        prod_qs = prod_qs.for_store(store)
    count_map = {
        row["category_id"]: row["cnt"]
        for row in prod_qs.values("category_id").annotate(cnt=Count("id"))
    }
    by_parent: dict[int | None, list[dict]] = defaultdict(list)
    q_low = (q or "").strip().lower()

    for c in cats:
        if not include_hidden and c.is_hidden:
            continue
        node = {
            "id": c.pk,
            "name": c.name,
            "description": c.description,
            "parent_id": c.parent_id,
            "sort_order": c.sort_order,
            "is_hidden": c.is_hidden,
            "direct_count": count_map.get(c.pk, 0),
            "total_count": count_map.get(c.pk, 0),
            "children": [],
        }
        by_parent[c.parent_id].append(node)

    def _attach(parent_id: int | None) -> list[dict]:
        items = []
        for node in by_parent.get(parent_id, []):
            node["children"] = _attach(node["id"])
            node["total_count"] += sum(ch["total_count"] for ch in node["children"])
            if q_low:
                matches_self = q_low in node["name"].lower() or q_low in node["description"].lower()
                if matches_self or node["children"]:
                    items.append(node)
            else:
                items.append(node)
        return items

    return _attach(None)


def flatten_category_tree(tree: list[dict], depth: int = 0) -> list[dict]:
    out = []
    for node in tree:
        out.append({**node, "depth": depth, "indent": "— " * depth})
        if node["children"]:
            out.extend(flatten_category_tree(node["children"], depth + 1))
    return out


@transaction.atomic
def save_category(
    shop,
    *,
    name: str,
    parent_id: int | None = None,
    description: str = "",
    is_hidden: bool = False,
    category: Category | None = None,
) -> Category:
    clean_name = (name or "").strip()
    if not clean_name:
        raise CatalogError("Group / Category name is required.")

    parent = None
    if parent_id:
        parent = Category.objects.filter(shop=shop, pk=parent_id).first()
        if not parent:
            raise CatalogError("Selected parent group was not found.")
        if category and category.pk:
            if parent.pk in category.descendant_ids():
                raise CatalogError("A group cannot be moved inside itself or its own subgroup.")

    dup_qs = Category.objects.filter(shop=shop, parent=parent, name__iexact=clean_name)
    if category and category.pk:
        dup_qs = dup_qs.exclude(pk=category.pk)
    if dup_qs.exists():
        raise CatalogError(f"A group named '{clean_name}' already exists at this level.")

    if category is None:
        max_order = Category.objects.filter(shop=shop, parent=parent).count()
        category = Category.objects.create(
            shop=shop,
            name=clean_name,
            parent=parent,
            description=(description or "").strip()[:250],
            is_hidden=bool(is_hidden),
            sort_order=max_order,
        )
    else:
        category.name = clean_name
        category.parent = parent
        category.description = (description or "").strip()[:250]
        category.is_hidden = bool(is_hidden)
        category.save()
    return category


@transaction.atomic
def delete_category(shop, category_id: int, *, move_to_id: int | None = None) -> str:
    cat = Category.objects.select_for_update().filter(shop=shop, pk=category_id).first()
    if not cat:
        raise CatalogError("Category group not found.")
    if cat.children.exists():
        raise CatalogError(
            f"Cannot delete '{cat.name}' because it contains subgroups. Delete or move its subgroups first."
        )
    prod_qs = Product.objects.filter(shop=shop, category=cat, is_deleted=False)
    prod_count = prod_qs.count()
    if prod_count > 0:
        if move_to_id:
            if int(move_to_id) == cat.pk:
                raise CatalogError("Destination group cannot be the group being deleted.")
            target = Category.objects.filter(shop=shop, pk=move_to_id).first()
            if not target:
                raise CatalogError("Destination group not found.")
            prod_qs.update(category=target)
        else:
            raise CatalogError(
                f"Cannot delete '{cat.name}': {prod_count} active product(s) belong to it. Move products first or select a destination group."
            )
    Product.objects.filter(shop=shop, category=cat, is_deleted=True).update(category=None)
    name = cat.name
    cat.delete()
    return name


@transaction.atomic
def reorder_categories(shop, items: list[dict]) -> int:
    """Persist drag-and-drop sort_order and optional parent reassignment safely."""
    cats = {c.pk: c for c in Category.objects.select_for_update().filter(shop=shop)}
    updates = []
    for idx, row in enumerate(items or []):
        cid = int(row.get("id") or 0)
        if cid not in cats:
            continue
        raw_pid = row.get("parent_id")
        pid = int(raw_pid) if raw_pid not in (None, "", "null", 0, "0") else None
        if pid is not None and pid not in cats:
            raise CatalogError("Invalid parent group in ordering payload.")
        if pid == cid:
            raise CatalogError("A group cannot be its own parent.")
        order_val = int(row.get("sort_order", idx))
        updates.append((cats[cid], pid, order_val))

    # Cycle check on proposed parent links
    proposed_parent = {c.pk: c.parent_id for c in cats.values()}
    for c, pid, _ in updates:
        proposed_parent[c.pk] = pid
    for cid in proposed_parent:
        seen = set()
        cur = cid
        while cur is not None:
            if cur in seen:
                raise CatalogError("Invalid nested hierarchy: circular group parent detected.")
            seen.add(cur)
            cur = proposed_parent.get(cur)

    for c, pid, order_val in updates:
        c.parent_id = pid
        c.sort_order = order_val
        c.save(update_fields=["parent_id", "sort_order"])
    return len(updates)


# --- Product Lifecycle: Soft Delete, Restore, Purge, Duplicate, Merge ---
def _has_transaction_history(product: Product) -> bool:
    return (
        SaleItem.objects.filter(product=product).exists()
        or PurchaseItem.objects.filter(product=product).exists()
        or SalesReturnItem.objects.filter(product=product).exists()
        or PurchaseReturnItem.objects.filter(product=product).exists()
        or StockTransferItem.objects.filter(product=product).exists()
    )


@transaction.atomic
def soft_delete_products(shop, product_ids: list[int], actor: User, *, store: Store | None = None) -> int:
    qs = Product.objects.select_for_update().filter(shop=shop, pk__in=product_ids, is_deleted=False)
    now = timezone.now()
    count = 0
    for p in qs:
        p.is_deleted = True
        p.is_active = False
        p.deleted_at = now
        p.deleted_by = actor
        p.save(update_fields=["is_deleted", "is_active", "deleted_at", "deleted_by"])
        log_product_activity(
            shop, product=p, actor=actor, store=store,
            action="product.delete",
            summary=f"Moved {p.name} ({p.sku}) to Trash",
        )
        count += 1
    return count


@transaction.atomic
def restore_products(shop, product_ids: list[int], actor: User, *, store: Store | None = None) -> dict:
    qs = Product.objects.select_for_update().filter(shop=shop, pk__in=product_ids, is_deleted=True)
    restored = 0
    skipped = []
    for p in qs:
        conflict = Product.objects.filter(shop=shop, is_deleted=False, sku__iexact=p.sku).exclude(pk=p.pk).exists()
        if conflict:
            skipped.append(f"{p.name} (SKU '{p.sku}' is now used by an active product)")
            continue
        p.is_deleted = False
        p.is_active = True
        p.deleted_at = None
        p.deleted_by = None
        p.merged_into = None
        p.save(update_fields=["is_deleted", "is_active", "deleted_at", "deleted_by", "merged_into"])
        log_product_activity(
            shop, product=p, actor=actor, store=store,
            action="product.restore",
            summary=f"Restored {p.name} ({p.sku}) from Trash",
        )
        restored += 1
    return {"restored": restored, "skipped": skipped}


@transaction.atomic
def purge_products(shop, product_ids: list[int], actor: User, *, store: Store | None = None) -> dict:
    """Permanently purge products ONLY if they have zero sales/purchase/return/transfer history."""
    qs = Product.objects.select_for_update().filter(shop=shop, pk__in=product_ids)
    purged = 0
    blocked = []
    for p in qs:
        if _has_transaction_history(p):
            blocked.append(f"{p.name} ({p.sku}) has historical transactions and cannot be purged.")
            continue
        name, sku, pid = p.name, p.sku, p.pk
        log_product_activity(
            shop, product=None, product_name=name, product_sku=sku, actor=actor, store=store,
            action="product.purge",
            summary=f"Permanently purged unused product {name} ({sku})",
            details={"purged_product_id": pid},
        )
        p.delete()
        purged += 1
    return {"purged": purged, "blocked": blocked}


@transaction.atomic
def duplicate_product(shop, product_id: int, actor: User, *, store: Store | None = None) -> Product:
    check_plan_limit(shop, "products")
    orig = Product.objects.filter(shop=shop, pk=product_id, is_deleted=False).first()
    if not orig:
        raise CatalogError("Product not found.")

    base_sku = f"{orig.sku}-COPY"[:44]
    candidate = base_sku
    idx = 2
    while Product.objects.filter(shop=shop, is_deleted=False, sku__iexact=candidate).exists():
        candidate = f"{base_sku[:42]}-{idx}"
        idx += 1

    copy_obj = Product.objects.create(
        shop=shop,
        store=store or orig.store,
        category=orig.category,
        supplier=orig.supplier,
        product_type=orig.product_type,
        name=f"{orig.name} (Copy)"[:150],
        sku=candidate,
        barcode="",
        brand=orig.brand,
        product_group=orig.product_group,
        variant=orig.variant,
        colour=orig.colour,
        size=orig.size,
        weight=orig.weight,
        mrp=orig.mrp,
        cost_price=orig.cost_price,
        sell_price=orig.sell_price,
        discount_pct=orig.discount_pct,
        tax_category=orig.tax_category,
        gst_rate=orig.gst_rate,
        cess_rate=orig.cess_rate,
        hsn_code=orig.hsn_code,
        unit=orig.unit,
        tax_inclusive=orig.tax_inclusive,
        is_exempt=orig.is_exempt,
        tax_effective_from=orig.tax_effective_from,
        gst_tax_rate=orig.gst_tax_rate,
        woo_tax_class=orig.woo_tax_class,
        reorder_level=orig.reorder_level,
        is_active=True,
    )
    log_product_activity(
        shop, product=copy_obj, actor=actor, store=store,
        action="product.duplicate",
        summary=f"Duplicated from {orig.name} ({orig.sku}) as {copy_obj.sku}",
        details={"source_product_id": orig.pk, "source_sku": orig.sku},
    )
    return copy_obj


@transaction.atomic
def toggle_product_active(shop, product_id: int, actor: User, *, active: bool | None = None, store: Store | None = None) -> Product:
    p = Product.objects.select_for_update().filter(shop=shop, pk=product_id, is_deleted=False).first()
    if not p:
        raise CatalogError("Product not found.")
    new_state = (not p.is_active) if active is None else bool(active)
    if p.is_active != new_state:
        p.is_active = new_state
        p.save(update_fields=["is_active"])
        log_product_activity(
            shop, product=p, actor=actor, store=store,
            action="product.activate" if new_state else "product.deactivate",
            summary=f"{'Activated' if new_state else 'Deactivated'} {p.name} ({p.sku})",
        )
    return p


@transaction.atomic
def merge_products(shop, *, source_ids: list[int], target_id: int, actor: User, store: Store | None = None) -> dict:
    """Transaction-safe merge of duplicate products into a primary target without losing history."""
    clean_sources = sorted({int(i) for i in source_ids if int(i) != int(target_id)})
    if not clean_sources:
        raise CatalogError("Select at least one source product distinct from the target product.")

    all_ids = sorted([int(target_id), *clean_sources])
    locked = {
        p.pk: p
        for p in Product.objects.select_for_update().filter(shop=shop, pk__in=all_ids, is_deleted=False).order_by("pk")
    }
    target = locked.get(int(target_id))
    if not target:
        raise CatalogError("Target product not found.")
    sources = [locked[sid] for sid in clean_sources if sid in locked]
    if not sources:
        raise CatalogError("No valid source products found to merge.")

    now = timezone.now()
    merged_skus = []
    moved_counts = {"sales": 0, "purchases": 0, "movements": 0, "returns": 0, "transfers": 0}

    for src in sources:
        moved_counts["sales"] += SaleItem.objects.filter(product=src).update(product=target)
        moved_counts["purchases"] += PurchaseItem.objects.filter(product=src).update(product=target)
        moved_counts["returns"] += (
            SalesReturnItem.objects.filter(product=src).update(product=target)
            + PurchaseReturnItem.objects.filter(product=src).update(product=target)
        )
        moved_counts["transfers"] += StockTransferItem.objects.filter(product=src).update(product=target)
        moved_counts["movements"] += StockMovement.objects.filter(product=src).update(product=target)

        if not target.barcode and src.barcode:
            target.barcode = src.barcode
            src.barcode = ""
            target.save(update_fields=["barcode"])
        if not target.hsn_code and src.hsn_code:
            target.hsn_code = src.hsn_code
            target.save(update_fields=["hsn_code"])

        src.is_deleted = True
        src.is_active = False
        src.deleted_at = now
        src.deleted_by = actor
        src.merged_into = target
        src.save(update_fields=["barcode", "is_deleted", "is_active", "deleted_at", "deleted_by", "merged_into"])
        merged_skus.append(f"{src.name} ({src.sku})")

    log_product_activity(
        shop, product=target, actor=actor, store=store,
        action="product.merge",
        summary=f"Merged {', '.join(merged_skus)} into {target.name} ({target.sku})",
        details={"source_ids": [s.pk for s in sources], "moved": moved_counts},
    )
    return {"target": target, "merged_count": len(sources), "moved": moved_counts}


# --- Bulk Operations (Preview + Atomic Execution) ---
def preview_or_apply_bulk(
    shop,
    *,
    product_ids: list[int],
    action: str,
    params: dict,
    actor: User,
    store: Store,
    preview_only: bool = False,
) -> dict:
    products = list(
        Product.objects.filter(shop=shop, pk__in=product_ids)
        .with_stock(store=store)
        .select_related("category")
        .order_by("name")
    )
    if not products:
        raise CatalogError("Select at least one product.")

    valid_actions = {
        "set_category", "set_brand", "set_gst", "set_hsn", "adjust_price",
        "set_discount", "adjust_stock", "activate", "deactivate", "soft_delete", "restore", "purge",
    }
    if action not in valid_actions:
        raise CatalogError("Unknown bulk action.")

    if action == "soft_delete":
        if preview_only:
            return {
                "action_label": "Move to Trash (Soft Delete)",
                "preview": [{"name": p.name, "sku": p.sku, "before": "Active" if p.is_active else "Inactive", "after": "Deleted (Trash)"} for p in products if not p.is_deleted],
            }
        cnt = soft_delete_products(shop, [p.pk for p in products], actor, store=store)
        return {"updated": cnt, "message": f"Moved {cnt} product(s) to Trash."}

    if action == "restore":
        if preview_only:
            return {
                "action_label": "Restore from Trash",
                "preview": [{"name": p.name, "sku": p.sku, "before": "Deleted", "after": "Active"} for p in products if p.is_deleted],
            }
        res = restore_products(shop, [p.pk for p in products], actor, store=store)
        msg = f"Restored {res['restored']} product(s)."
        if res["skipped"]:
            msg += f" Skipped {len(res['skipped'])}: {'; '.join(res['skipped'][:3])}"
        return {"updated": res["restored"], "message": msg, "warnings": res["skipped"]}

    if action == "purge":
        if preview_only:
            rows = []
            for p in products:
                blocked = _has_transaction_history(p)
                rows.append({
                    "name": p.name, "sku": p.sku, "before": "Deleted" if p.is_deleted else "Active",
                    "after": "Blocked (has sales/purchase history)" if blocked else "Permanent Delete",
                })
            return {"action_label": "Permanently Purge Unused Products", "preview": rows}
        res = purge_products(shop, [p.pk for p in products], actor, store=store)
        msg = f"Permanently purged {res['purged']} product(s)."
        if res["blocked"]:
            msg += f" Protected {len(res['blocked'])} with transaction history."
        return {"updated": res["purged"], "message": msg, "warnings": res["blocked"]}

    alive_products = [p for p in products if not p.is_deleted]
    if not alive_products:
        raise CatalogError("Selected products are deleted. Restore them first.")

    preview_rows = []
    if action == "set_category":
        cat_id = params.get("category_id") or ""
        cat = Category.objects.filter(shop=shop, pk=cat_id).first() if cat_id else None
        if cat_id and not cat:
            raise CatalogError("Selected category was not found.")
        label = f"Assign Category -> {cat.name if cat else 'None'}"
        for p in alive_products:
            preview_rows.append({"id": p.pk, "name": p.name, "sku": p.sku, "before": p.category.name if p.category else "—", "after": cat.name if cat else "—"})
        if preview_only:
            return {"action_label": label, "preview": preview_rows}
        with transaction.atomic():
            Product.objects.filter(shop=shop, pk__in=[p.pk for p in alive_products]).update(category=cat)
            for p in alive_products:
                log_product_activity(shop, product=p, actor=actor, store=store, action="bulk.category", summary=f"Category -> {cat.name if cat else 'None'}")
        return {"updated": len(alive_products), "message": f"Updated category for {len(alive_products)} product(s)."}

    if action == "set_brand":
        brand = (params.get("brand_name") or "").strip()[:100]
        for p in alive_products:
            preview_rows.append({"id": p.pk, "name": p.name, "sku": p.sku, "before": p.brand or "—", "after": brand or "—"})
        if preview_only:
            return {"action_label": f"Assign Brand -> {brand or 'Clear'}", "preview": preview_rows}
        with transaction.atomic():
            if brand:
                Brand.objects.get_or_create(shop=shop, name=brand)
            Product.objects.filter(shop=shop, pk__in=[p.pk for p in alive_products]).update(brand=brand)
            for p in alive_products:
                log_product_activity(shop, product=p, actor=actor, store=store, action="bulk.brand", summary=f"Brand -> {brand or 'None'}")
        return {"updated": len(alive_products), "message": f"Updated brand for {len(alive_products)} product(s)."}

    if action == "set_gst":
        try:
            rate = Decimal(str(params.get("gst_rate") or "0")).quantize(Decimal("0.01"))
        except InvalidOperation:
            raise CatalogError("Invalid GST rate.")
        if rate < 0 or rate > 100:
            raise CatalogError("GST rate must be between 0 and 100.")
        for p in alive_products:
            preview_rows.append({"id": p.pk, "name": p.name, "sku": p.sku, "before": f"{p.gst_rate}%", "after": f"{rate}%"})
        if preview_only:
            return {"action_label": f"Update GST Rate -> {rate}%", "preview": preview_rows}
        with transaction.atomic():
            Product.objects.filter(shop=shop, pk__in=[p.pk for p in alive_products]).update(gst_rate=rate)
            for p in alive_products:
                log_product_activity(shop, product=p, actor=actor, store=store, action="bulk.gst", summary=f"GST updated from {p.gst_rate}% to {rate}%")
        return {"updated": len(alive_products), "message": f"Updated GST rate for {len(alive_products)} product(s)."}

    if action == "set_hsn":
        hsn = (params.get("hsn_code") or "").strip()[:20]
        for p in alive_products:
            preview_rows.append({"id": p.pk, "name": p.name, "sku": p.sku, "before": p.hsn_code or "—", "after": hsn or "—"})
        if preview_only:
            return {"action_label": f"Assign HSN -> {hsn or 'Clear'}", "preview": preview_rows}
        with transaction.atomic():
            Product.objects.filter(shop=shop, pk__in=[p.pk for p in alive_products]).update(hsn_code=hsn)
            for p in alive_products:
                log_product_activity(shop, product=p, actor=actor, store=store, action="bulk.hsn", summary=f"HSN updated to {hsn or 'None'}")
        return {"updated": len(alive_products), "message": f"Updated HSN for {len(alive_products)} product(s)."}

    if action == "set_discount":
        try:
            disc = Decimal(str(params.get("discount_pct") or "0")).quantize(Decimal("0.01"))
        except InvalidOperation:
            raise CatalogError("Enter a valid discount percentage.")
        if disc < 0 or disc > 100:
            raise CatalogError("Discount % must be between 0 and 100.")
        for p in alive_products:
            preview_rows.append({"id": p.pk, "name": p.name, "sku": p.sku, "before": f"{p.discount_pct}%", "after": f"{disc}%"})
        if preview_only:
            return {"action_label": f"Set Default Discount -> {disc}%", "preview": preview_rows}
        with transaction.atomic():
            Product.objects.filter(shop=shop, pk__in=[p.pk for p in alive_products]).update(discount_pct=disc)
            for p in alive_products:
                log_product_activity(shop, product=p, actor=actor, store=store, action="bulk.discount", summary=f"Default discount -> {disc}%")
        return {"updated": len(alive_products), "message": f"Updated discount for {len(alive_products)} product(s)."}

    if action == "adjust_price":
        mode = params.get("price_mode", "fixed")
        try:
            val = Decimal(str(params.get("price_value") or "0"))
        except InvalidOperation:
            raise CatalogError("Enter a valid price number.")
        if val < 0:
            raise CatalogError("Price value cannot be negative.")
        computed = []
        for p in alive_products:
            if mode == "pct_up":
                new_p = (p.sell_price * (Decimal("100") + val) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            elif mode == "pct_down":
                new_p = max(ZERO, (p.sell_price * (Decimal("100") - val) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            else:
                new_p = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if p.mrp is not None and new_p > p.mrp:
                new_p = p.mrp
            computed.append((p, new_p))
            preview_rows.append({"id": p.pk, "name": p.name, "sku": p.sku, "before": f"₹{p.sell_price}", "after": f"₹{new_p}"})
        if preview_only:
            return {"action_label": "Bulk Selling Price Update", "preview": preview_rows}
        with transaction.atomic():
            for p, new_p in computed:
                old_p = p.sell_price
                if old_p != new_p:
                    p.sell_price = new_p
                    p.save(update_fields=["sell_price"])
                    log_product_activity(
                        shop, product=p, actor=actor, store=store,
                        action="bulk.price",
                        summary=f"Price changed ₹{old_p} -> ₹{new_p}",
                    )
        return {"updated": len(computed), "message": f"Updated selling price for {len(computed)} product(s)."}

    if action == "adjust_stock":
        stk_mode = params.get("stock_mode", "add")  # add / subtract / set
        try:
            qty_val = Decimal(str(params.get("stock_qty") or "0")).quantize(Decimal("0.01"))
        except InvalidOperation:
            raise CatalogError("Enter a valid stock quantity.")
        note = (params.get("stock_note") or "Bulk stock adjustment").strip()[:200]
        if stk_mode in ("add", "subtract") and qty_val <= 0:
            raise CatalogError("Adjustment quantity must be greater than zero.")
        deltas = []
        for p in alive_products:
            cur = Decimal(p.stock or 0).quantize(Decimal("0.01"))
            if stk_mode == "set":
                delta = (qty_val - cur).quantize(Decimal("0.01"))
                target_stk = qty_val
            elif stk_mode == "subtract":
                delta = -qty_val
                target_stk = cur - qty_val
            else:
                delta = qty_val
                target_stk = cur + qty_val
            deltas.append((p, cur, delta, target_stk))
            preview_rows.append({"id": p.pk, "name": p.name, "sku": p.sku, "before": f"{cur:g}", "after": f"{target_stk:g} ({delta:+g})"})
        if preview_only:
            return {"action_label": f"Bulk Stock Adjustment ({store.name})", "preview": preview_rows}
        updated = 0
        with transaction.atomic():
            for p, cur, delta, target_stk in deltas:
                if delta != ZERO:
                    StockMovement.objects.create(
                        shop=shop, store=store, product=p, qty=delta,
                        kind=StockMovement.Kind.ADJUSTMENT, note=note,
                    )
                    log_product_activity(
                        shop, product=p, actor=actor, store=store,
                        action="bulk.stock",
                        summary=f"Stock adjusted {cur:g} -> {target_stk:g} ({delta:+g}) in {store.name}",
                    )
                    updated += 1
        return {"updated": updated, "message": f"Recorded stock movements for {updated} product(s)."}

    # activate / deactivate
    make_active = action == "activate"
    for p in alive_products:
        preview_rows.append({"id": p.pk, "name": p.name, "sku": p.sku, "before": "Active" if p.is_active else "Inactive", "after": "Active" if make_active else "Inactive"})
    if preview_only:
        return {"action_label": f"{'Activate' if make_active else 'Deactivate'} Products", "preview": preview_rows}
    with transaction.atomic():
        Product.objects.filter(shop=shop, pk__in=[p.pk for p in alive_products]).update(is_active=make_active)
        for p in alive_products:
            log_product_activity(shop, product=p, actor=actor, store=store, action=f"bulk.{action}", summary=f"{'Activated' if make_active else 'Deactivated'} {p.name}")
    return {"updated": len(alive_products), "message": f"{'Activated' if make_active else 'Deactivated'} {len(alive_products)} product(s)."}


# --- Product Maintenance & Inventory Valuation ---
def find_duplicate_products(shop, store: Store | None = None) -> dict:
    qs = Product.objects.filter(shop=shop, is_deleted=False).with_stock(store=store).select_related("category")
    if store is not None:
        qs = qs.for_store(store)
    products = list(qs.order_by("name"))

    by_name: dict[str, list[Product]] = defaultdict(list)
    by_barcode: dict[str, list[Product]] = defaultdict(list)
    for p in products:
        norm = " ".join(p.name.lower().split())
        if norm:
            by_name[norm].append(p)
        bc = (p.barcode or "").strip()
        if bc:
            by_barcode[bc].append(p)

    name_groups = [{"key": k, "reason": "Matching product name", "items": v} for k, v in by_name.items() if len(v) > 1]
    barcode_groups = [{"key": k, "reason": "Shared barcode", "items": v} for k, v in by_barcode.items() if len(v) > 1]
    return {"groups": [*barcode_groups, *name_groups], "total_groups": len(barcode_groups) + len(name_groups)}


def build_maintenance_diagnostics(shop, store: Store | None = None) -> dict:
    qs = Product.objects.filter(shop=shop, is_deleted=False).with_stock(store=store).select_related("category")
    if store is not None:
        qs = qs.for_store(store)
    products = list(qs.order_by("name"))

    missing_barcode = [p for p in products if not (p.barcode or "").strip()]
    missing_sku = [p for p in products if not (p.sku or "").strip()]
    inactive_products = [p for p in products if not p.is_active]
    low_stock = [p for p in products if p.stock > 0 and p.stock <= p.reorder_level]
    out_of_stock = [p for p in products if p.stock <= 0]

    validation_issues = []
    for p in products:
        issues = []
        if p.sell_price <= ZERO:
            issues.append("Selling price is 0")
        if p.mrp is not None and p.sell_price > p.mrp:
            issues.append("Sell price exceeds MRP")
        if p.cost_price > p.sell_price and p.sell_price > ZERO:
            issues.append("Cost price higher than selling price")
        if not (p.hsn_code or "").strip():
            issues.append("Missing HSN code")
        if p.stock < ZERO:
            issues.append(f"Negative stock ({p.stock:g})")
        if issues:
            validation_issues.append({"product": p, "issues": issues})

    return {
        "missing_barcode": missing_barcode,
        "missing_sku": missing_sku,
        "inactive_products": inactive_products,
        "low_stock": low_stock,
        "out_of_stock": out_of_stock,
        "validation_issues": validation_issues,
        "total_products": len(products),
    }


def build_inventory_valuation(shop, store: Store | None = None) -> dict:
    qs = Product.objects.filter(shop=shop, is_deleted=False).with_stock(store=store).select_related("category")
    if store is not None:
        qs = qs.for_store(store)
    rows = []
    total_units = ZERO
    total_cost_val = ZERO
    total_retail_val = ZERO

    for p in qs.order_by("name"):
        stk = max(ZERO, Decimal(p.stock or 0).quantize(Decimal("0.01")))
        cost_val = (stk * p.cost_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        retail_val = (stk * p.sell_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        margin_val = (retail_val - cost_val).quantize(Decimal("0.01"))
        total_units += stk
        total_cost_val += cost_val
        total_retail_val += retail_val
        rows.append({
            "product": p,
            "stock": stk,
            "cost_value": cost_val,
            "retail_value": retail_val,
            "potential_margin": margin_val,
        })

    potential_profit = (total_retail_val - total_cost_val).quantize(Decimal("0.01"))
    margin_pct = ((potential_profit / total_retail_val) * Decimal("100")).quantize(Decimal("0.01")) if total_retail_val > ZERO else ZERO
    return {
        "rows": rows,
        "total_skus": len(rows),
        "total_units": total_units,
        "total_cost_value": total_cost_val,
        "total_retail_value": total_retail_val,
        "potential_profit": potential_profit,
        "margin_pct": margin_pct,
    }
