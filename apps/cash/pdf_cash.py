import zlib


def _pdf_text(val: str) -> str:
    clean = (val or "").replace("₹", "Rs.").encode("latin-1", "replace").decode("latin-1")
    return clean.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _draw_text(ops: list[str], x: float, y: float, text: str, *, size: float = 9.0, bold: bool = False):
    font = "/F2" if bold else "/F1"
    ops.append(f"BT {font} {size:.1f} Tf {x:.2f} {y:.2f} Td ({_pdf_text(text)}) Tj ET")


def build_cash_report_pdf(title: str, subtitle: str, summary_rows: list[tuple[str, str]], table_headers: list[str], table_rows: list[list[str]]) -> bytes:
    """Generate clean vector A4 PDF 1.4 cash audit / EOD closing report with zero external dependencies."""
    page_w, page_h = 595.28, 841.89
    margin = 40.0
    pages_ops: list[list[str]] = []
    ops: list[str] = []
    y = page_h - margin

    def new_page():
        nonlocal ops, y
        if ops:
            pages_ops.append(ops)
        ops = []
        y = page_h - margin
        _draw_text(ops, margin, y, title[:80], size=14.0, bold=True)
        y -= 16
        _draw_text(ops, margin, y, subtitle[:95], size=9.0, bold=False)
        y -= 10
        ops.append(f"0.6 w 0.8 0.83 0.88 RG {margin:.2f} {y:.2f} m {page_w - margin:.2f} {y:.2f} l S 0 0 0 RG 0 0 0 rg")
        y -= 16

    new_page()

    if summary_rows:
        _draw_text(ops, margin, y, "Financial Summary", size=10.5, bold=True)
        y -= 14
        for label, val in summary_rows:
            if y < margin + 30:
                new_page()
            _draw_text(ops, margin + 4, y, f"{label}:", size=9.0)
            _draw_text(ops, margin + 220, y, str(val), size=9.0, bold=True)
            y -= 13
        y -= 8

    if table_headers:
        if y < margin + 50:
            new_page()
        col_w = (page_w - 2 * margin) / max(1, len(table_headers))
        for idx, hdr in enumerate(table_headers):
            _draw_text(ops, margin + idx * col_w, y, str(hdr)[:22], size=8.5, bold=True)
        y -= 6
        ops.append(f"0.5 w 0.82 0.84 0.88 RG {margin:.2f} {y:.2f} m {page_w - margin:.2f} {y:.2f} l S 0 0 0 RG")
        y -= 13
        for row in table_rows:
            if y < margin + 25:
                new_page()
                for idx, hdr in enumerate(table_headers):
                    _draw_text(ops, margin + idx * col_w, y, str(hdr)[:22], size=8.5, bold=True)
                y -= 16
            for idx, cell in enumerate(row[:len(table_headers)]):
                _draw_text(ops, margin + idx * col_w, y, str(cell)[:24], size=8.0)
            y -= 12

    if ops:
        pages_ops.append(ops)
    if not pages_ops:
        pages_ops.append([])

    objects: list[bytes] = []
    page_ids = []
    next_id = 5
    page_entries = []
    for _ in pages_ops:
        pid = next_id
        cid = next_id + 1
        next_id += 2
        page_ids.append(pid)
        page_entries.append((pid, cid))

    objects.append(b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n")
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects.append(f"2 0 obj << /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >> endobj\n".encode())
    objects.append(b"3 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >> endobj\n")
    objects.append(b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >> endobj\n")

    for (pid, cid), page_ops in zip(page_entries, pages_ops):
        stream = zlib.compress("\n".join(page_ops).encode("latin-1", "replace"))
        objects.append(
            f"{pid} 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_w:.2f} {page_h:.2f}] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {cid} 0 R >> endobj\n".encode()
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
    out.extend(f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())
    return bytes(out)
