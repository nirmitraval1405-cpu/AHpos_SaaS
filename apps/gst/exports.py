import csv
from decimal import Decimal
from io import BytesIO, StringIO
from xml.sax.saxutils import escape
import zipfile
import zlib

from django.utils import timezone
from .services import amount_in_words_inr, _sale_tax_split


def _pdf_safe(val: str) -> str:
    clean = (val or "").replace("₹", "Rs.").encode("latin-1", "replace").decode("latin-1")
    return clean.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _compile_pdf(pages_ops: list[list[str]], page_w: float = 595.28, page_h: float = 841.89) -> bytes:
    """Zero-dependency pure-Python PDF generator for A4 Tax Invoices and GST Reports."""
    objects: list[bytes | None] = [None]

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects) - 1

    f1 = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    f2 = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    pages_id = add_obj(b"")
    kids = []
    for ops in pages_ops:
        stream = zlib.compress("\n".join(ops).encode("latin-1", "replace"))
        content_id = add_obj(f"<< /Length {len(stream)} /Filter /FlateDecode >>\nstream\n".encode("ascii") + stream + b"\nendstream")
        page_id = add_obj(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {page_w:.2f} {page_h:.2f}] "
            f"/Resources << /Font << /F1 {f1} 0 R /F2 {f2} 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii")
        )
        kids.append(f"{page_id} 0 R")
    objects[pages_id] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode("ascii")
    catalog_id = add_obj(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii"))

    buf = BytesIO()
    buf.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0] * len(objects)
    for idx in range(1, len(objects)):
        offsets[idx] = buf.tell()
        buf.write(f"{idx} 0 obj\n".encode("ascii"))
        buf.write(objects[idx] or b"")
        buf.write(b"\nendobj\n")
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects)}\n0000000000 65535 f \n".encode("ascii"))
    for idx in range(1, len(objects)):
        buf.write(f"{offsets[idx]:010d} 00000 n \n".encode("ascii"))
    buf.write(f"trailer\n<< /Size {len(objects)} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF".encode("ascii"))
    return buf.getvalue()


def _txt(ops: list[str], x: float, y: float, text: str, size: float = 9.0, bold: bool = False):
    font = "/F2" if bold else "/F1"
    ops.append(f"BT {font} {size:.1f} Tf {x:.2f} {y:.2f} Td ({_pdf_safe(text)}) Tj ET")


def build_gst_invoice_pdf(sale, store, cfg) -> bytes:
    """Generate an A4 GST Tax Invoice PDF cleanly with full supplier, buyer, HSN, and tax breakdown."""
    ops: list[str] = ["0 0 0 rg 0 0 0 RG 0.6 w"]
    y = 800.0
    supplier_name = (cfg.legal_name or cfg.trade_name or store.name or sale.shop.name)[:50]
    _txt(ops, 40, y, "TAX INVOICE" if cfg.gst_enabled and cfg.gst_registration_type == "regular" else "BILL OF SUPPLY", size=14, bold=True)
    _txt(ops, 360, y, f"Invoice #: {sale.invoice_no}", size=10, bold=True)
    y -= 16
    _txt(ops, 40, y, supplier_name, size=11, bold=True)
    _txt(ops, 360, y, f"Date: {timezone.localtime(sale.created_at).strftime('%d-%b-%Y %I:%M %p')}", size=8.5)
    y -= 13
    sup_gstin = sale.supplier_gstin_snapshot or store.gst_no or sale.shop.gst_no or "Unregistered"
    _txt(ops, 40, y, f"GSTIN: {sup_gstin}", size=8.5)
    _txt(ops, 360, y, f"Place of Supply: {sale.place_of_supply or 'Local'} ({sale.supply_type.upper()})", size=8.5)
    y -= 12
    addr = (store.address or sale.shop.address or "").replace("\n", ", ")[:85]
    if addr:
        _txt(ops, 40, y, addr, size=8.0)
        y -= 12
    if sale.is_reverse_charge:
        _txt(ops, 40, y, "Tax Payable on Reverse Charge: YES", size=8.5, bold=True)
        y -= 12

    ops.append(f"40 {y:.2f} m 555 {y:.2f} l S")
    y -= 14
    cust_name = sale.customer.name if sale.customer else "Walk-in Customer (B2C)"
    _txt(ops, 40, y, f"Bill To: {cust_name}", size=9.5, bold=True)
    cust_gst = sale.customer_gstin_snapshot or (sale.customer.tax_number if sale.customer else "")
    if cust_gst:
        _txt(ops, 360, y, f"Customer GSTIN: {cust_gst}", size=8.5, bold=True)
    y -= 14
    ops.append(f"40 {y:.2f} m 555 {y:.2f} l S")
    y -= 14

    # Table Header
    _txt(ops, 40, y, "Item", size=8, bold=True)
    _txt(ops, 200, y, "HSN", size=8, bold=True)
    _txt(ops, 255, y, "Qty", size=8, bold=True)
    _txt(ops, 300, y, "Taxable", size=8, bold=True)
    _txt(ops, 365, y, "CGST", size=8, bold=True)
    _txt(ops, 420, y, "SGST/UT", size=8, bold=True)
    _txt(ops, 475, y, "IGST", size=8, bold=True)
    _txt(ops, 520, y, "Total", size=8, bold=True)
    y -= 6
    ops.append(f"40 {y:.2f} m 555 {y:.2f} l S")
    y -= 13

    for it in sale.items.select_related("product"):
        if y < 120:
            break
        taxable = it.taxable_amount if it.taxable_amount > 0 else it.line_total
        line_tot = (taxable + it.tax_amount) if it.taxable_amount > 0 else it.line_total
        _txt(ops, 40, y, (it.product.name or "")[:28], size=8)
        _txt(ops, 200, y, (it.hsn_code or it.product.hsn_code or "-")[:8], size=8)
        _txt(ops, 255, y, f"{it.qty} {it.unit or 'PCS'}", size=8)
        _txt(ops, 300, y, f"{taxable:.2f}", size=8)
        _txt(ops, 365, y, f"{it.cgst_amount:.2f}", size=8)
        _txt(ops, 420, y, f"{(it.sgst_amount + it.utgst_amount):.2f}", size=8)
        _txt(ops, 475, y, f"{it.igst_amount:.2f}", size=8)
        _txt(ops, 520, y, f"{line_tot:.2f}", size=8, bold=True)
        y -= 13

    ops.append(f"40 {y:.2f} m 555 {y:.2f} l S")
    y -= 16
    tx, cg, sg, ig, ut, cs = _sale_tax_split(sale)
    _txt(ops, 360, y, f"Taxable Value: Rs.{tx:.2f}", size=9)
    _txt(ops, 40, y, f"Amount in Words:", size=8, bold=True)
    y -= 12
    _txt(ops, 40, y, amount_in_words_inr(sale.total)[:62], size=8)
    _txt(ops, 360, y, f"CGST: Rs.{cg:.2f}  SGST/UT: Rs.{(sg + ut):.2f}", size=9)
    y -= 12
    _txt(ops, 360, y, f"IGST: Rs.{ig:.2f}  Cess: Rs.{cs:.2f}", size=9)
    y -= 15
    _txt(ops, 360, y, f"GRAND TOTAL: Rs.{sale.total:.2f}", size=11, bold=True)
    y -= 24
    _txt(ops, 40, y, "Declaration: Generated by AHPOS for retail billing. Not an IRP/e-Invoice portal submission.", size=7.5)
    return _compile_pdf([ops])


def build_gst_report_csv(title: str, data: dict) -> str:
    sio = StringIO()
    writer = csv.writer(sio)
    writer.writerow([title])
    if data.get("note"):
        writer.writerow([data["note"]])
    writer.writerow([])
    writer.writerow(data["columns"])
    for row in data["rows"]:
        writer.writerow(row)
    return sio.getvalue()


def build_gst_report_xlsx(title: str, data: dict) -> bytes:
    """Build a standard Excel 2007+ .xlsx workbook purely using zipfile + XML."""
    def col_letter(idx: int) -> str:
        res = ""
        n = idx + 1
        while n > 0:
            n, r = divmod(n - 1, 26)
            res = chr(65 + r) + res
        return res

    rows_all = [[title], [data.get("note", "")], [], data["columns"], *data["rows"]]
    sheet_rows_xml = []
    for r_idx, row in enumerate(rows_all, start=1):
        cells = []
        for c_idx, val in enumerate(row):
            ref = f"{col_letter(c_idx)}{r_idx}"
            s_val = str(val if val is not None else "")
            try:
                num = Decimal(s_val.replace(",", ""))
                if r_idx > 4 and s_val.replace(".", "", 1).replace("-", "", 1).isdigit():
                    cells.append(f'<c r="{ref}"><v>{num}</v></c>')
                    continue
            except Exception:
                pass
            cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(s_val)}</t></is></c>')
        sheet_rows_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows_xml)}</sheetData>'
        '</worksheet>'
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
    rels = (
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
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="GST Report" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return out.getvalue()


def build_gst_report_pdf(title: str, data: dict, shop_name: str, date_label: str) -> bytes:
    pages: list[list[str]] = []
    ops: list[str] = ["0 0 0 rg 0 0 0 RG"]
    y = 805.0
    _txt(ops, 36, y, f"{shop_name} — {title}", size=12, bold=True)
    y -= 14
    _txt(ops, 36, y, f"Period: {date_label}", size=8.5)
    y -= 12
    if data.get("note"):
        _txt(ops, 36, y, data["note"][:95], size=7.5)
        y -= 14
    headers = " | ".join(str(c) for c in data["columns"])[:105]
    _txt(ops, 36, y, headers, size=7.5, bold=True)
    y -= 6
    ops.append(f"36 {y:.2f} m 560 {y:.2f} l S")
    y -= 12
    for row in data["rows"]:
        if y < 48:
            pages.append(ops)
            ops = ["0 0 0 rg 0 0 0 RG"]
            y = 805.0
            _txt(ops, 36, y, headers, size=7.5, bold=True)
            y -= 14
        line = " | ".join(str(v) for v in row)[:108]
        _txt(ops, 36, y, line, size=7.5)
        y -= 11
    pages.append(ops)
    return _compile_pdf(pages)
