import csv
from decimal import Decimal
from io import BytesIO, StringIO
from xml.sax.saxutils import escape
import zipfile

from django.utils import timezone

from apps.gst.exports import _compile_pdf, _txt

EXPORT_COLUMNS = [
    ("name", "Product Name"),
    ("sku", "SKU"),
    ("barcode", "Barcode"),
    ("category", "Category"),
    ("brand", "Brand"),
    ("supplier", "Supplier"),
    ("product_type", "Type"),
    ("cost_price", "Purchase Price"),
    ("sell_price", "Selling Price"),
    ("mrp", "MRP"),
    ("discount_pct", "Discount %"),
    ("gst_rate", "GST %"),
    ("hsn_code", "HSN Code"),
    ("stock", "Stock"),
    ("status", "Status"),
]
EXPORT_COLUMN_MAP = dict(EXPORT_COLUMNS)
DEFAULT_EXPORT_COLUMNS = ["name", "sku", "barcode", "category", "brand", "cost_price", "sell_price", "mrp", "stock", "gst_rate", "status"]


def resolve_export_columns(raw_cols: list[str] | None) -> list[str]:
    if not raw_cols:
        return list(DEFAULT_EXPORT_COLUMNS)
    valid = [c for c in raw_cols if c in EXPORT_COLUMN_MAP]
    return valid or list(DEFAULT_EXPORT_COLUMNS)


def _cell_value(product, col_key: str) -> str:
    if col_key == "name":
        return product.name
    if col_key == "sku":
        return product.sku
    if col_key == "barcode":
        return product.barcode or ""
    if col_key == "category":
        return product.category.name if product.category else ""
    if col_key == "brand":
        return product.brand or ""
    if col_key == "supplier":
        return product.supplier.name if product.supplier else ""
    if col_key == "product_type":
        return product.get_product_type_display()
    if col_key == "cost_price":
        return f"{Decimal(str(product.cost_price or 0)):.2f}"
    if col_key == "sell_price":
        return f"{Decimal(str(product.sell_price or 0)):.2f}"
    if col_key == "mrp":
        return f"{Decimal(str(product.mrp)):.2f}" if product.mrp is not None else ""
    if col_key == "discount_pct":
        return f"{Decimal(str(product.discount_pct or 0)):.2f}"
    if col_key == "gst_rate":
        return f"{Decimal(str(product.gst_rate or 0)):.2f}"
    if col_key == "hsn_code":
        return product.hsn_code or ""
    if col_key == "stock":
        stk = getattr(product, "stock", Decimal("0"))
        return f"{Decimal(stk or 0):g}"
    if col_key == "status":
        if product.is_deleted:
            return "Deleted"
        return "Active" if product.is_active else "Inactive"
    return ""


def build_products_csv(products, columns: list[str]) -> bytes:
    cols = resolve_export_columns(columns)
    buf = StringIO()
    w = csv.writer(buf)
    w.writerow([EXPORT_COLUMN_MAP[c] for c in cols])
    for p in products:
        w.writerow([_cell_value(p, c) for c in cols])
    return buf.getvalue().encode("utf-8-sig")


def _col_letter(idx: int) -> str:
    res = ""
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res = chr(65 + rem) + res
    return res


def build_products_xlsx(products, columns: list[str], sheet_title: str = "Products") -> bytes:
    """Zero-dependency pure-Python .xlsx spreadsheet generator."""
    cols = resolve_export_columns(columns)
    all_rows = [[EXPORT_COLUMN_MAP[c] for c in cols]]
    for p in products:
        all_rows.append([_cell_value(p, c) for c in cols])

    sheet_rows_xml = []
    for r_idx, row in enumerate(all_rows, start=1):
        cells_xml = []
        for c_idx, val in enumerate(row):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            cells_xml.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(val))}</t></is></c>')
        sheet_rows_xml.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows_xml)}</sheetData>'
        '</worksheet>'
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{escape(sheet_title[:31])}" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>'
    )
    rels_root = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    )

    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels_root)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return out.getvalue()


def build_products_pdf(products, columns: list[str], *, shop, store, filter_summary: str = "") -> bytes:
    """Export filtered/selected product catalog to a printable A4 PDF."""
    cols = resolve_export_columns(columns)[:8]
    pages: list[list[str]] = []
    prod_list = list(products)
    now_str = timezone.localtime().strftime("%d %b %Y, %I:%M %p")
    biz_title = f"{shop.name} — {store.name}" if store else shop.name

    col_w = 515.0 / max(len(cols), 1)

    def _new_page(page_no: int) -> tuple[list[str], float]:
        ops = ["0 0 0 rg 0 0 0 RG 0.5 w"]
        _txt(ops, 40, 804, biz_title[:65], size=12, bold=True)
        _txt(ops, 40, 789, f"Product Inventory Report · Generated {now_str} · Page {page_no}", size=8.5)
        if filter_summary:
            _txt(ops, 40, 775, f"Filters: {filter_summary[:95]}", size=8)
            header_y = 752.0
        else:
            header_y = 764.0
        ops.append(f"40 {header_y + 10:.2f} m 555 {header_y + 10:.2f} l S")
        for idx, c in enumerate(cols):
            _txt(ops, 40 + idx * col_w, header_y, EXPORT_COLUMN_MAP[c][:16], size=7.5, bold=True)
        ops.append(f"40 {header_y - 5:.2f} m 555 {header_y - 5:.2f} l S")
        return ops, header_y - 18.0

    ops, y = _new_page(1)
    page_no = 1
    max_chars = max(8, int(col_w // 4.5))
    for p in prod_list:
        if y < 52:
            pages.append(ops)
            page_no += 1
            ops, y = _new_page(page_no)
        for idx, c in enumerate(cols):
            val = _cell_value(p, c)[:max_chars]
            _txt(ops, 40 + idx * col_w, y, val, size=7.5)
        y -= 14.0
    _txt(ops, 40, 30, f"Total items: {len(prod_list)}", size=8, bold=True)
    pages.append(ops)
    return _compile_pdf(pages)
