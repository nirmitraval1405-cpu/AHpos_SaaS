import csv
from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO
import xml.etree.ElementTree as ET
import zipfile

from django.db import transaction

from apps.settings_app.permissions import PlanLimitError, check_plan_limit
from .barcode import validate_barcode
from .exports import build_products_xlsx
from .models import Brand, Category, Product, StockMovement
from .services import CatalogError, log_product_activity

MAX_IMPORT_BYTES = 5 * 1024 * 1024  # 5 MB

TARGET_FIELDS = [
    ("name", "Product Name *"),
    ("sku", "SKU *"),
    ("barcode", "Barcode"),
    ("category", "Category"),
    ("brand", "Brand"),
    ("product_type", "Product Type"),
    ("cost_price", "Purchase Price"),
    ("sell_price", "Selling Price *"),
    ("mrp", "MRP"),
    ("discount_pct", "Discount %"),
    ("gst_rate", "GST %"),
    ("hsn_code", "HSN Code"),
    ("opening_stock", "Opening Stock"),
    ("reorder_level", "Reorder Level"),
    ("is_active", "Active (yes/no)"),
]

_HEADER_ALIASES = {
    "name": "name", "product name": "name", "product": "name", "item name": "name",
    "sku": "sku", "item code": "sku", "code": "sku",
    "barcode": "barcode", "ean": "barcode", "upc": "barcode",
    "category": "category", "group": "category",
    "brand": "brand",
    "type": "product_type", "product type": "product_type",
    "purchase price": "cost_price", "cost price": "cost_price", "cost": "cost_price",
    "selling price": "sell_price", "sale price": "sell_price", "sell price": "sell_price", "price": "sell_price",
    "mrp": "mrp",
    "discount": "discount_pct", "discount %": "discount_pct",
    "gst": "gst_rate", "gst %": "gst_rate", "gst rate": "gst_rate", "tax %": "gst_rate",
    "hsn": "hsn_code", "hsn code": "hsn_code",
    "stock": "opening_stock", "opening stock": "opening_stock", "qty": "opening_stock",
    "reorder": "reorder_level", "reorder level": "reorder_level",
    "status": "is_active", "active": "is_active",
}


def build_sample_csv() -> bytes:
    buf = StringIO()
    w = csv.writer(buf)
    w.writerow(["Product Name", "SKU", "Barcode", "Category", "Brand", "Purchase Price", "Selling Price", "MRP", "GST %", "HSN Code", "Opening Stock", "Reorder Level", "Active"])
    w.writerow(["Crystal Clear Epoxy Resin 1kg", "RES-101", "8901234567890", "Resins", "Artyflakes", "650.00", "999.00", "1250.00", "18.00", "390730", "25", "5", "yes"])
    w.writerow(["Silicone Coaster Mold", "MLD-204", "", "Molds", "Artyflakes", "120.00", "249.00", "299.00", "18.00", "392690", "40", "10", "yes"])
    return buf.getvalue().encode("utf-8-sig")


def build_sample_xlsx() -> bytes:
    class _Dummy:
        pass
    p1 = _Dummy()
    p1.name, p1.sku, p1.barcode = "Crystal Clear Epoxy Resin 1kg", "RES-101", "8901234567890"
    p1.category = type("C", (), {"name": "Resins"})()
    p1.brand, p1.supplier = "Artyflakes", None
    p1.get_product_type_display = lambda: "Standard"
    p1.cost_price, p1.sell_price, p1.mrp = Decimal("650.00"), Decimal("999.00"), Decimal("1250.00")
    p1.discount_pct, p1.gst_rate, p1.hsn_code, p1.stock = Decimal("0"), Decimal("18.00"), "390730", Decimal("25")
    p1.is_deleted, p1.is_active = False, True
    cols = ["name", "sku", "barcode", "category", "brand", "cost_price", "sell_price", "mrp", "gst_rate", "hsn_code", "stock", "status"]
    return build_products_xlsx([p1], cols, sheet_title="Sample Import")


def _parse_xlsx_rows(raw_bytes: bytes) -> tuple[list[str], list[list[str]]]:
    try:
        zf = zipfile.ZipFile(BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise CatalogError("Invalid Excel (.xlsx) file.") from exc

    ns = {"main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    shared_strings: list[str] = []
    if "xl/sharedStrings.xml" in zf.namelist():
        ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
        for si in ss_root.findall("main:si", ns):
            texts = [t.text or "" for t in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")]
            shared_strings.append("".join(texts))

    sheet_candidates = [n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")]
    if not sheet_candidates:
        raise CatalogError("No worksheet found inside the uploaded Excel file.")
    sheet_root = ET.fromstring(zf.read(sorted(sheet_candidates)[0]))

    def _col_idx(ref: str) -> int:
        letters = "".join(ch for ch in ref if ch.isalpha()).upper()
        val = 0
        for ch in letters:
            val = val * 26 + (ord(ch) - 64)
        return max(0, val - 1)

    parsed_rows: list[list[str]] = []
    for row_el in sheet_root.findall(".//main:sheetData/main:row", ns):
        row_map: dict[int, str] = {}
        max_col = -1
        for cell in row_el.findall("main:c", ns):
            ref = cell.attrib.get("r", "")
            idx = _col_idx(ref) if ref else (max_col + 1)
            max_col = max(max_col, idx)
            ctype = cell.attrib.get("t", "")
            if ctype == "inlineStr":
                txt = "".join(t.text or "" for t in cell.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t"))
            else:
                v_el = cell.find("main:v", ns)
                txt = v_el.text if v_el is not None and v_el.text is not None else ""
                if ctype == "s" and txt.isdigit() and int(txt) < len(shared_strings):
                    txt = shared_strings[int(txt)]
            row_map[idx] = txt.strip()
        if max_col >= 0:
            line = [row_map.get(i, "") for i in range(max_col + 1)]
            if any(line):
                parsed_rows.append(line)

    if not parsed_rows:
        raise CatalogError("The uploaded Excel sheet is empty.")
    return parsed_rows[0], parsed_rows[1:]


def parse_tabular_upload(uploaded_file) -> tuple[list[str], list[list[str]]]:
    if not uploaded_file:
        raise CatalogError("Select a CSV or Excel (.xlsx) file to upload.")
    if uploaded_file.size > MAX_IMPORT_BYTES:
        raise CatalogError("Import file must be 5 MB or smaller.")
    name = (uploaded_file.name or "").lower()
    raw = uploaded_file.read()
    if name.endswith(".xlsx"):
        return _parse_xlsx_rows(raw)
    if name.endswith(".csv"):
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1", "replace")
        rows = [r for r in csv.reader(StringIO(text)) if any(cell.strip() for cell in r)]
        if not rows:
            raise CatalogError("The uploaded CSV file is empty.")
        return [c.strip() for c in rows[0]], [[c.strip() for c in r] for r in rows[1:]]
    raise CatalogError("Unsupported file format. Upload a .csv or .xlsx file.")


def auto_map_columns(headers: list[str]) -> dict[str, int]:
    """Map target Product fields to 0-based file column indices."""
    mapping: dict[str, int] = {}
    for idx, h in enumerate(headers):
        norm = " ".join((h or "").strip().lower().replace("_", " ").split())
        target = _HEADER_ALIASES.get(norm)
        if target and target not in mapping:
            mapping[target] = idx
    return mapping


def _dec(val: str, default: Decimal | None = Decimal("0.00")) -> Decimal | None:
    clean = (val or "").strip().replace(",", "").replace("₹", "")
    if not clean:
        return default
    try:
        return Decimal(clean).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise CatalogError(f"Invalid numeric value '{val}'")


def validate_and_preview_import(
    shop,
    headers: list[str],
    raw_rows: list[list[str]],
    mapping: dict[str, int | None],
    *,
    mode: str = "upsert",  # create | update | upsert
    barcode_type: str = "code128",
    store=None,
) -> dict:
    existing_by_sku = {
        p.sku.lower(): p
        for p in Product.objects.filter(shop=shop, is_deleted=False)
    }
    store_product_ids: set[int] = set()
    if store is not None:
        store_product_ids = set(
            Product.objects.filter(shop=shop, is_deleted=False).for_store(store).values_list("id", flat=True)
        )
    existing_by_barcode = {
        p.barcode: p
        for p in Product.objects.filter(shop=shop, is_deleted=False).exclude(barcode="")
    }
    seen_skus_in_file: set[str] = set()
    seen_barcodes_in_file: set[str] = set()
    seen_target_ids_in_file: set[int] = set()

    validated_rows = []
    counts = {"create": 0, "update": 0, "skip": 0, "error": 0}

    def _cell(row: list[str], field: str) -> str:
        idx = mapping.get(field)
        if idx is None or idx < 0 or idx >= len(row):
            return ""
        return (row[idx] or "").strip()

    for row_num, row in enumerate(raw_rows[:1000], start=2):
        errors = []
        sku = _cell(row, "sku")
        name = _cell(row, "name")
        barcode = _cell(row, "barcode")
        category = _cell(row, "category")
        brand = _cell(row, "brand")
        hsn = _cell(row, "hsn_code")[:20]
        ptype = (_cell(row, "product_type") or "standard").lower()
        if ptype not in ("standard", "variant", "service", "bundle"):
            ptype = "standard"

        if not sku:
            errors.append("Missing SKU")
        elif sku.lower() in seen_skus_in_file:
            errors.append(f"Duplicate SKU '{sku}' in uploaded file")
        else:
            seen_skus_in_file.add(sku.lower())

        existing = existing_by_sku.get(sku.lower()) if sku else None
        matched_by_barcode = False
        if existing is None and barcode:
            bc_match = existing_by_barcode.get(barcode)
            if bc_match is not None:
                existing = bc_match
                matched_by_barcode = True

        if existing is not None and not errors:
            if existing.pk in seen_target_ids_in_file:
                errors.append(f"Product '{existing.sku}' appears multiple times in uploaded file")
            else:
                seen_target_ids_in_file.add(existing.pk)

        action = "SKIP"
        if not errors:
            if existing:
                if mode == "create":
                    action = "SKIP"
                else:
                    action = "UPDATE"
            else:
                if mode == "update":
                    action = "SKIP"
                else:
                    action = "CREATE"

        if action == "CREATE" and not name:
            errors.append("Product Name is required for new products")

        if barcode:
            ok_bc, bc_err = validate_barcode(barcode, barcode_type)
            if not ok_bc:
                errors.append(bc_err)
            elif barcode in seen_barcodes_in_file:
                errors.append(f"Duplicate barcode '{barcode}' in file")
            elif not matched_by_barcode:
                bc_owner = existing_by_barcode.get(barcode)
                if bc_owner and (existing is None or bc_owner.pk != existing.pk):
                    errors.append(f"Barcode '{barcode}' already assigned to SKU {bc_owner.sku}")
            seen_barcodes_in_file.add(barcode)

        try:
            sell_price = _dec(_cell(row, "sell_price"), default=None)
            cost_price = _dec(_cell(row, "cost_price"), default=Decimal("0.00"))
            mrp = _dec(_cell(row, "mrp"), default=None)
            gst_rate = _dec(_cell(row, "gst_rate"), default=Decimal("0.00"))
            discount_pct = _dec(_cell(row, "discount_pct"), default=Decimal("0.00"))
            opening_stock = _dec(_cell(row, "opening_stock"), default=Decimal("0.00"))
            reorder_level = _dec(_cell(row, "reorder_level"), default=Decimal("5.00"))
        except CatalogError as e:
            errors.append(str(e))
            sell_price = cost_price = mrp = gst_rate = discount_pct = opening_stock = reorder_level = Decimal("0.00")

        if action == "CREATE" and sell_price is None:
            errors.append("Selling Price is required for new products")
        if sell_price is not None and sell_price < 0:
            errors.append("Selling Price cannot be negative")
        if cost_price is not None and cost_price < 0:
            errors.append("Purchase Price cannot be negative")
        if mrp is not None and sell_price is not None and sell_price > mrp:
            errors.append("Selling Price exceeds MRP")
        if gst_rate is not None and (gst_rate < 0 or gst_rate > 100):
            errors.append("GST % must be between 0 and 100")
        if discount_pct is not None and (discount_pct < 0 or discount_pct > 100):
            errors.append("Discount % must be between 0 and 100")

        raw_active = _cell(row, "is_active").lower()
        is_active = False if raw_active in ("no", "0", "false", "inactive") else True

        if errors:
            action = "ERROR"
            counts["error"] += 1
        elif action == "CREATE":
            counts["create"] += 1
        elif action == "UPDATE":
            counts["update"] += 1
        else:
            counts["skip"] += 1

        validated_rows.append({
            "row_num": row_num,
            "action": action,
            "branch_link": bool(existing and store is not None and existing.pk not in store_product_ids and action == "UPDATE"),
            "errors": errors,
            "data": {
                "sku": sku,
                "name": name,
                "barcode": barcode,
                "category": category,
                "brand": brand,
                "product_type": ptype,
                "cost_price": str(cost_price if cost_price is not None else Decimal("0.00")),
                "sell_price": str(sell_price) if sell_price is not None else "",
                "mrp": str(mrp) if mrp is not None else "",
                "gst_rate": str(gst_rate if gst_rate is not None else Decimal("0.00")),
                "discount_pct": str(discount_pct if discount_pct is not None else Decimal("0.00")),
                "hsn_code": hsn,
                "opening_stock": str(opening_stock if opening_stock is not None else Decimal("0.00")),
                "has_opening_stock": bool(_cell(row, "opening_stock")),
                "reorder_level": str(reorder_level if reorder_level is not None else Decimal("5.00")),
                "target_id": existing.pk if existing else None,
                "is_active": is_active,
            },
        })

    return {"counts": counts, "rows": validated_rows}


@transaction.atomic
def execute_import(shop, store, actor, validated_rows: list[dict]) -> dict:
    created_cnt = 0
    updated_cnt = 0
    skipped_cnt = 0
    error_rows = []
    cat_cache = {c.name.lower(): c for c in Category.objects.filter(shop=shop)}
    brand_cache = {b.name.lower(): b for b in Brand.objects.filter(shop=shop)}

    for item in validated_rows:
        act = item["action"]
        d = item["data"]
        if act == "ERROR":
            error_rows.append({"row_num": item["row_num"], "sku": d["sku"], "errors": item["errors"]})
            continue
        if act == "SKIP":
            skipped_cnt += 1
            continue

        cat_obj = None
        if d["category"]:
            cat_key = d["category"].lower()
            cat_obj = cat_cache.get(cat_key)
            if not cat_obj:
                cat_obj = Category.objects.create(shop=shop, name=d["category"][:100])
                cat_cache[cat_key] = cat_obj
        if d["brand"]:
            b_key = d["brand"].lower()
            if b_key not in brand_cache:
                brand_cache[b_key] = Brand.objects.create(shop=shop, name=d["brand"][:100])

        if act == "CREATE":
            try:
                check_plan_limit(shop, "products")
            except PlanLimitError as e:
                error_rows.append({"row_num": item["row_num"], "sku": d["sku"], "errors": [str(e)]})
                continue
            p = Product.objects.create(
                shop=shop,
                store=store,
                name=d["name"][:150],
                sku=d["sku"][:50],
                barcode=d["barcode"][:50],
                category=cat_obj,
                brand=d["brand"][:100],
                product_type=d["product_type"],
                cost_price=Decimal(d["cost_price"]),
                sell_price=Decimal(d["sell_price"]),
                mrp=Decimal(d["mrp"]) if d["mrp"] else None,
                gst_rate=Decimal(d["gst_rate"]),
                discount_pct=Decimal(d["discount_pct"]),
                hsn_code=d["hsn_code"],
                reorder_level=Decimal(d["reorder_level"]),
                is_active=d["is_active"],
            )
            open_stk = Decimal(d["opening_stock"] or "0")
            if open_stk > 0:
                StockMovement.objects.create(
                    shop=shop, store=store, product=p, qty=open_stk,
                    kind=StockMovement.Kind.OPENING, note="Imported opening stock",
                )
            log_product_activity(shop, product=p, actor=actor, store=store, action="import.create", summary=f"Imported new product {p.name} ({p.sku})")
            created_cnt += 1
        elif act == "UPDATE":
            target_id = d.get("target_id")
            qs_upd = Product.objects.select_for_update().filter(shop=shop, is_deleted=False)
            p = qs_upd.filter(pk=target_id).first() if target_id else qs_upd.filter(sku__iexact=d["sku"]).first()
            if not p:
                skipped_cnt += 1
                continue
            if d["sku"] and d["sku"].lower() != p.sku.lower():
                sku_taken = Product.objects.filter(shop=shop, is_deleted=False, sku__iexact=d["sku"]).exclude(pk=p.pk).exists()
                if not sku_taken:
                    p.sku = d["sku"][:50]
            if d["name"]:
                p.name = d["name"][:150]
            if d["barcode"]:
                p.barcode = d["barcode"][:50]
            if cat_obj is not None:
                p.category = cat_obj
            if d["brand"]:
                p.brand = d["brand"][:100]
            if d["product_type"]:
                p.product_type = d["product_type"]
            if d["sell_price"]:
                p.sell_price = Decimal(d["sell_price"])
            if d["mrp"]:
                p.mrp = Decimal(d["mrp"])
            if d["cost_price"]:
                p.cost_price = Decimal(d["cost_price"])
            if d["gst_rate"]:
                p.gst_rate = Decimal(d["gst_rate"])
            if d["discount_pct"]:
                p.discount_pct = Decimal(d["discount_pct"])
            if d["hsn_code"]:
                p.hsn_code = d["hsn_code"]
            p.is_active = d["is_active"]
            p.save()

            # Ensure the imported product is linked & stocked in the active target branch
            in_store = (
                p.store_id == store.pk
                or (store.includes_legacy() and p.store_id is None)
                or StockMovement.objects.filter(shop=shop, store=store, product=p).exists()
            )
            open_stk = Decimal(d.get("opening_stock") or "0")
            if not in_store:
                StockMovement.objects.create(
                    shop=shop,
                    store=store,
                    product=p,
                    qty=open_stk if open_stk > 0 else Decimal("0.00"),
                    kind=StockMovement.Kind.OPENING,
                    note=f"Linked to {store.name} via import",
                )
            elif d.get("has_opening_stock"):
                current_stk = p.stock_for_store(store)
                delta = (open_stk - current_stk).quantize(Decimal("0.01"))
                if delta != Decimal("0.00"):
                    StockMovement.objects.create(
                        shop=shop,
                        store=store,
                        product=p,
                        qty=delta,
                        kind=StockMovement.Kind.ADJUSTMENT,
                        note=f"Updated stock via import ({store.name}: {current_stk} -> {open_stk})",
                    )

            log_product_activity(shop, product=p, actor=actor, store=store, action="import.update", summary=f"Updated via import ({store.name}): {p.name} ({p.sku})")
            updated_cnt += 1

    return {"created": created_cnt, "updated": updated_cnt, "skipped": skipped_cnt, "errors": error_rows}
