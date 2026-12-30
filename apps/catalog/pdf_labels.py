from decimal import Decimal
import zlib

from .barcode import barcode_bits, barcode_layout_metrics, qr_matrix

MM_TO_PT = 72.0 / 25.4


def _pdf_text(val: str) -> str:
    clean = (val or "").replace("₹", "Rs.").encode("latin-1", "replace").decode("latin-1")
    return clean.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _draw_text(ops: list[str], x: float, y: float, text: str, *, size: float = 7.5, bold: bool = False):
    font = "/F2" if bold else "/F1"
    ops.append(f"BT {font} {size:.1f} Tf {x:.2f} {y:.2f} Td ({_pdf_text(text)}) Tj ET")


def _draw_label(ops: list[str], x0: float, y0: float, w: float, h: float, item: dict, cfg: dict, store_name: str, currency: str):
    cur = "Rs." if currency == "₹" else currency
    is_roll = cfg.get("paper_type", "a4") in ("thermal", "sticker")
    pad = 3.5 if is_roll else 4.0
    if not is_roll:
        ops.append(f"0.85 w 0.85 0.88 0.92 RG {x0:.2f} {y0:.2f} {w:.2f} {h:.2f} re S 0 0 0 RG 0 0 0 rg")
    else:
        ops.append("0 0 0 RG 0 0 0 rg")

    y = y0 + h - pad - 7.5
    if cfg.get("show_store_name") and store_name:
        _draw_text(ops, x0 + pad, y, store_name[:28], size=6.5, bold=True)
        y -= 8.5

    if cfg.get("show_product_name", True):
        _draw_text(ops, x0 + pad, y, (item["name"] or "")[:30], size=8.0, bold=True)
        y -= 9.5

    meta_parts = []
    if cfg.get("show_sku") and item.get("sku"):
        meta_parts.append(f"SKU: {item['sku']}")
    if cfg.get("show_variant") and item.get("variant"):
        meta_parts.append(item["variant"])
    if cfg.get("show_colour") and item.get("colour"):
        meta_parts.append(item["colour"])
    if cfg.get("show_size") and item.get("size"):
        meta_parts.append(item["size"])
    if cfg.get("show_weight") and item.get("weight"):
        meta_parts.append(item["weight"])
    if meta_parts:
        _draw_text(ops, x0 + pad, y, " | ".join(meta_parts)[:38], size=6.5, bold=is_roll)
        y -= 7.8

    # Price row
    price_parts = []
    if cfg.get("show_sell_price", True):
        price_parts.append(f"{cur}{item['sell_price']}")
    if cfg.get("show_mrp") and item.get("mrp"):
        price_parts.append(f"MRP {cur}{item['mrp']}")
    if cfg.get("show_discount_pct") and item.get("discount_pct"):
        price_parts.append(f"{item['discount_pct']}% OFF")
    if cfg.get("show_discount_amt") and item.get("discount_amt"):
        price_parts.append(f"Save {cur}{item['discount_amt']}")
    if cfg.get("show_gst") and item.get("gst_rate"):
        price_parts.append(f"GST {item['gst_rate']}%")
    if price_parts:
        _draw_text(ops, x0 + pad, y, "  ".join(price_parts)[:40], size=7.5, bold=True)
        y -= 8.8

    # Barcode graphic (snapped to exact integer printer-dot modules for crisp thermal output)
    code = (item.get("barcode") or item.get("sku") or "").strip()
    btype = cfg.get("barcode_type", "code128")
    if cfg.get("show_barcode", True) and code:
        text_pt = max(5.0, min(14.0, float(cfg.get("barcode_text_pt") or 6.5)))
        num_h = (text_pt + 2.5) if cfg.get("show_barcode_number", True) else 2.0
        by = y0 + pad + num_h
        max_avail_h = max(12.0, y - by)
        dpi = int(cfg.get("printer_dpi") or (203 if is_roll else 300))
        bw_val = float(cfg.get("barcode_width_mm") or 0)
        metrics = barcode_layout_metrics(
            code,
            btype,
            label_width_mm=w / MM_TO_PT,
            label_height_mm=h / MM_TO_PT,
            dpi=dpi,
            barcode_width_mm=bw_val if bw_val > 0 else None,
            barcode_height_mm=float(cfg.get("barcode_height_mm") or 9.0),
            scale_pct=float(cfg.get("barcode_scale_pct") or 100.0),
            quiet_left_mm=float(cfg["quiet_left_mm"]) if cfg.get("quiet_left_mm") is not None else None,
            quiet_right_mm=float(cfg["quiet_right_mm"]) if cfg.get("quiet_right_mm") is not None else None,
        )
        req_h_pt = float(metrics.get("height_mm") or 9.0) * MM_TO_PT
        avail_h = min(max_avail_h, max(12.0, req_h_pt))
        avail_w = max(20.0, w - 2 * pad)
        if btype == "qr":
            mat = qr_matrix(code)
            side = min(avail_h, avail_w)
            cell = side / len(mat)
            bx = x0 + (w - side) / 2
            for r, row in enumerate(mat):
                for c, val in enumerate(row):
                    if val:
                        ops.append(f"{bx + c * cell:.2f} {by + side - (r + 1) * cell:.2f} {cell:.2f} {cell:.2f} re f")
        else:
            bits = metrics.get("bits") or barcode_bits(code, btype)
            if bits:
                dot_pt = 72.0 / dpi
                mod_w = max(1, int(metrics.get("module_dots") or 2)) * dot_pt
                lq_pt = float(metrics.get("left_quiet_dots") or (7 * metrics.get("module_dots", 2))) * dot_pt
                rq_pt = float(metrics.get("right_quiet_dots") or (7 * metrics.get("module_dots", 2))) * dot_pt
                total_w_pt = mod_w * len(bits) + lq_pt + rq_pt
                start_x = x0 + max(1.0, (w - total_w_pt) / 2) + lq_pt
                i = 0
                while i < len(bits):
                    if bits[i]:
                        j = i + 1
                        while j < len(bits) and bits[j]:
                            j += 1
                        ops.append(f"{start_x + i * mod_w:.2f} {by:.2f} {(j - i) * mod_w:.2f} {avail_h:.2f} re f")
                        i = j
                    else:
                        i += 1
        if cfg.get("show_barcode_number", True):
            _draw_text(ops, x0 + pad, y0 + pad + 1.5, code[:32], size=text_pt, bold=True)


def build_labels_pdf(items: list[dict], cfg: dict, store_name: str, currency: str = "₹") -> bytes:
    """Build a multi-page vector PDF 1.4 document with exact physical mm label dimensions."""
    w_mm = float(cfg.get("width_mm") or 50)
    h_mm = float(cfg.get("height_mm") or 30)

    lbl_w = max(15.0, w_mm) * MM_TO_PT
    lbl_h = max(10.0, h_mm) * MM_TO_PT
    paper = cfg.get("paper_type", "a4")

    pages_ops: list[tuple[float, float, list[str]]] = []
    if paper in ("thermal", "sticker"):
        for item in items:
            ops: list[str] = []
            _draw_label(ops, 0, 0, lbl_w, lbl_h, item, cfg, store_name, currency)
            pages_ops.append((lbl_w, lbl_h, ops))
    else:
        is_landscape = cfg.get("orientation") == "landscape"
        page_w = (297.0 if is_landscape else 210.0) * MM_TO_PT
        page_h = (210.0 if is_landscape else 297.0) * MM_TO_PT
        margin = max(0.0, float(cfg.get("margin_mm") or 6)) * MM_TO_PT
        gap_x = max(0.0, float(cfg.get("gap_x_mm") or 3)) * MM_TO_PT
        gap_y = max(0.0, float(cfg.get("gap_y_mm") or 3)) * MM_TO_PT
        max_cols = max(1, int((page_w - 2 * margin + gap_x) // (lbl_w + gap_x)))
        max_rows = max(1, int((page_h - 2 * margin + gap_y) // (lbl_h + gap_y)))
        cols = min(max(1, int(cfg.get("cols") or 3)), max_cols)
        rows = min(max(1, int(cfg.get("rows") or 8)), max_rows)
        per_page = cols * rows

        for start in range(0, max(1, len(items)), per_page):
            chunk = items[start:start + per_page]
            ops = []
            for idx, item in enumerate(chunk):
                r = idx // cols
                c = idx % cols
                x0 = margin + c * (lbl_w + gap_x)
                y0 = page_h - margin - (r + 1) * lbl_h - r * gap_y
                if x0 + lbl_w <= page_w + 1 and y0 >= -1:
                    _draw_label(ops, x0, y0, lbl_w, lbl_h, item, cfg, store_name, currency)
            pages_ops.append((page_w, page_h, ops))

    if not pages_ops:
        pages_ops.append((595.28, 841.89, []))

    # Assemble minimal PDF 1.4 objects
    objects: list[bytes] = []
    font1_id = 3
    font2_id = 4
    page_ids: list[int] = []
    next_id = 5
    page_entries: list[tuple[int, float, float, int]] = []
    for pw, ph, ops in pages_ops:
        pid = next_id
        cid = next_id + 1
        next_id += 2
        page_ids.append(pid)
        page_entries.append((pid, pw, ph, cid))

    # Obj 1: Catalog, Obj 2: Pages, Obj 3: F1 Helvetica, Obj 4: F2 Helvetica-Bold
    objects.append(b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n")
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects.append(f"2 0 obj << /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >> endobj\n".encode())
    objects.append(b"3 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >> endobj\n")
    objects.append(b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >> endobj\n")

    for (pid, pw, ph, cid), (_pw, _ph, ops) in zip(page_entries, pages_ops):
        stream = zlib.compress("\n".join(ops).encode("latin-1", "replace"))
        objects.append(
            f"{pid} 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 {pw:.2f} {ph:.2f}] "
            f"/Resources << /Font << /F1 {font1_id} 0 R /F2 {font2_id} 0 R >> >> "
            f"/Contents {cid} 0 R >> endobj\n".encode()
        )
        objects.append(
            f"{cid} 0 obj << /Length {len(stream)} /Filter /FlateDecode >> stream\n".encode()
            + stream
            + b"\nendstream endobj\n"
        )

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    )
    return bytes(out)
