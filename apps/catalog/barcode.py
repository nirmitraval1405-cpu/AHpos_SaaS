import base64
import random
import struct
import zlib
from xml.sax.saxutils import escape

# Code 128 bar/space module widths (values 0..105) per ISO/IEC 15417
_CODE128_PATTERNS = (
    "212222", "222122", "222221", "121223", "121322", "131222", "122213", "122312",
    "132212", "221213", "221312", "231212", "112232", "122132", "122231", "113222",
    "123122", "123221", "223211", "221132", "221231", "213212", "223112", "312131",
    "311222", "321122", "321221", "312212", "322112", "322211", "212123", "212321",
    "232121", "111323", "131123", "131321", "112313", "132113", "132311", "211313",
    "231113", "231311", "112133", "112331", "132131", "113123", "113321", "133121",
    "313121", "211331", "231131", "213113", "213311", "213131", "311123", "311321",
    "331121", "312113", "312311", "332111", "314111", "221411", "431111", "111224",
    "111422", "121124", "121421", "141122", "141221", "112214", "112412", "122114",
    "122411", "142112", "142211", "241211", "221114", "413111", "241112", "134111",
    "111242", "121142", "121241", "114212", "124112", "124211", "411212", "421112",
    "421211", "212141", "214121", "412121", "111143", "111341", "131141", "114113",
    "114311", "411113", "411311", "113141", "114131", "311141", "411131", "211412",
    "211214", "211232",
)
_CODE128_STOP = "2331112"
_START_B = 104
_START_C = 105
_CODE_C = 99
_CODE_B = 100

# EAN / UPC module encodings per ISO/IEC 15420
_EAN_L = ("0001101", "0011001", "0010011", "0111101", "0100011", "0110001", "0101111", "0111011", "0110111", "0001011")
_EAN_G = ("0100111", "0110011", "0011011", "0100001", "0011101", "0111001", "0000101", "0010001", "0001001", "0010111")
_EAN_R = ("1110010", "1100110", "1101100", "1000010", "1011100", "1001110", "1010000", "1000100", "1001000", "1110100")
_EAN_PARITY = ("LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG", "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL")


def ean13_check_digit(first_twelve: str) -> str:
    """Compute the GS1 EAN-13 check digit for a 12-digit numeric string."""
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(first_twelve))
    return str((10 - (total % 10)) % 10)


def ean8_check_digit(first_seven: str) -> str:
    """Compute the GS1 EAN-8 check digit for a 7-digit numeric string."""
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(first_seven))
    return str((10 - (total % 10)) % 10)


def upca_check_digit(first_eleven: str) -> str:
    """Compute the GS1 UPC-A check digit for an 11-digit numeric string."""
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(first_eleven))
    return str((10 - (total % 10)) % 10)


def validate_barcode(value: str, barcode_type: str = "code128") -> tuple[bool, str]:
    """Validate a barcode string against the selected standard."""
    val = (value or "").strip()
    if not val:
        return False, "Barcode cannot be empty."
    if barcode_type == "ean13":
        if not val.isdigit() or len(val) != 13:
            return False, "EAN-13 must be exactly 13 digits."
        if val[-1] != ean13_check_digit(val[:12]):
            return False, "Invalid EAN-13 check digit."
    elif barcode_type == "ean8":
        if not val.isdigit() or len(val) != 8:
            return False, "EAN-8 must be exactly 8 digits."
        if val[-1] != ean8_check_digit(val[:7]):
            return False, "Invalid EAN-8 check digit."
    elif barcode_type == "upc_a":
        if not val.isdigit() or len(val) != 12:
            return False, "UPC-A must be exactly 12 digits."
        if val[-1] != upca_check_digit(val[:11]):
            return False, "Invalid UPC-A check digit."
    elif barcode_type == "qr":
        if len(val) > 120:
            return False, "QR payload must be 120 characters or fewer."
    else:
        if any(ord(ch) < 32 or ord(ch) > 126 for ch in val) or len(val) > 50:
            return False, "Code 128 supports up to 50 printable ASCII characters."
    return True, ""


def generate_ean13(shop_id: int) -> str:
    prefix = f"20{shop_id % 100:02d}"
    body = "".join(str(random.randint(0, 9)) for _ in range(8))
    base = prefix + body
    return base + ean13_check_digit(base)


def generate_ean8(shop_id: int) -> str:
    base = f"2{shop_id % 10}{''.join(str(random.randint(0, 9)) for _ in range(5))}"
    return base + ean8_check_digit(base)


def generate_upca(shop_id: int) -> str:
    base = f"4{shop_id % 100:02d}{''.join(str(random.randint(0, 9)) for _ in range(8))}"
    return base + upca_check_digit(base)


def generate_unique_barcode(shop, barcode_type: str = "ean13") -> str:
    """Return an unused barcode matching the requested format within the shop."""
    from .models import Product

    for _ in range(60):
        if barcode_type == "ean8":
            candidate = generate_ean8(shop.id)
        elif barcode_type == "upc_a":
            candidate = generate_upca(shop.id)
        elif barcode_type in ("code128", "qr"):
            candidate = f"AH{shop.id:02d}{random.randint(100000, 999999)}"
        else:
            candidate = generate_ean13(shop.id)
        if not Product.objects.filter(shop=shop, barcode=candidate).exists():
            return candidate
    raise RuntimeError("Unable to generate a unique barcode.")


def _widths_to_bits(pattern: str) -> list[int]:
    bits = []
    for idx, ch in enumerate(pattern):
        val = 1 if idx % 2 == 0 else 0
        bits.extend([val] * int(ch))
    return bits


def _encode_code128(clean: str) -> list[int]:
    """Encode printable ASCII using optimal Code 128 Set B/C switching (halves width for digits)."""
    n = len(clean)

    def digit_run(pos: int) -> int:
        k = pos
        while k < n and "0" <= clean[k] <= "9":
            k += 1
        return k - pos

    idx = 0
    first_digits = digit_run(0)
    if first_digits >= 4 or (first_digits == 2 and n == 2):
        mode = "C"
        codes = [_START_C]
    else:
        mode = "B"
        codes = [_START_B]

    while idx < n:
        if mode == "C":
            if idx + 1 < n and "0" <= clean[idx] <= "9" and "0" <= clean[idx + 1] <= "9":
                codes.append(int(clean[idx:idx + 2]))
                idx += 2
            else:
                codes.append(_CODE_B)
                mode = "B"
        else:
            d = digit_run(idx)
            if d >= 6 or (d >= 4 and (d % 2 == 0 or idx + d < n)):
                codes.append(_CODE_C)
                mode = "C"
            else:
                codes.append(ord(clean[idx]) - 32)
                idx += 1

    checksum = (codes[0] + sum(i * v for i, v in enumerate(codes[1:], start=1))) % 103
    codes.append(checksum)
    return codes


def barcode_bits(text: str, barcode_type: str = "code128") -> list[int]:
    """Return 1D module bitstring (1=black bar, 0=space) for the barcode format."""
    val = (text or "").strip()
    ok, _ = validate_barcode(val, barcode_type)
    eff_type = barcode_type if ok else "code128"

    if eff_type == "ean13":
        first = int(val[0])
        parity = _EAN_PARITY[first]
        bits = [1, 0, 1]
        for digit_ch, par in zip(val[1:7], parity):
            bits.extend(int(b) for b in (_EAN_L if par == "L" else _EAN_G)[int(digit_ch)])
        bits.extend([0, 1, 0, 1, 0])
        for digit_ch in val[7:13]:
            bits.extend(int(b) for b in _EAN_R[int(digit_ch)])
        bits.extend([1, 0, 1])
        return bits

    if eff_type == "upc_a":
        return barcode_bits("0" + val, "ean13")

    if eff_type == "ean8":
        bits = [1, 0, 1]
        for digit_ch in val[:4]:
            bits.extend(int(b) for b in _EAN_L[int(digit_ch)])
        bits.extend([0, 1, 0, 1, 0])
        for digit_ch in val[4:8]:
            bits.extend(int(b) for b in _EAN_R[int(digit_ch)])
        bits.extend([1, 0, 1])
        return bits

    clean = "".join(ch for ch in val if 32 <= ord(ch) <= 126)
    if not clean:
        return []
    bits = []
    for code in _encode_code128(clean):
        bits.extend(_widths_to_bits(_CODE128_PATTERNS[code]))
    bits.extend(_widths_to_bits(_CODE128_STOP))
    return bits


# --- Pure-Python QR Code (Versions 1..4, Byte Mode, ECC Level L) ---
_QR_SPECS = (
    # (version, size, total_data_codewords, ec_codewords, align_pos)
    (1, 21, 19, 7, ()),
    (2, 25, 34, 10, (18,)),
    (3, 29, 55, 15, (22,)),
    (4, 33, 80, 20, (26,)),
)


def _gf_mul(a: int, b: int) -> int:
    res = 0
    for _ in range(8):
        if b & 1:
            res ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x11D
        b >>= 1
    return res


def _rs_ecc(data: list[int], ec_len: int) -> list[int]:
    gen = [1]
    for i in range(ec_len):
        alpha = 1
        for _ in range(i):
            alpha = _gf_mul(alpha, 2)
        nxt = [0] * (len(gen) + 1)
        for j, g in enumerate(gen):
            nxt[j] ^= g
            nxt[j + 1] ^= _gf_mul(g, alpha)
        gen = nxt
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = rem[i]
        if coef:
            for j, g in enumerate(gen):
                rem[i + j] ^= _gf_mul(g, coef)
    return rem[len(data):]


def qr_matrix(text: str) -> list[list[int]]:
    """Build a standard QR code boolean matrix (Byte mode, ECC-L)."""
    raw = text.encode("utf-8")[:78]
    spec = next((s for s in _QR_SPECS if len(raw) + 2 <= s[2]), _QR_SPECS[-1])
    _ver, size, data_cap, ec_len, align = spec

    bits = []
    def push(val: int, length: int):
        for shift in range(length - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(raw), 8)
    for b in raw:
        push(b, 8)
    push(0, min(4, data_cap * 8 - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    pad_bytes = [0xEC, 0x11]
    idx = 0
    while len(bits) < data_cap * 8:
        push(pad_bytes[idx % 2], 8)
        idx += 1

    data_cw = [sum(bits[i + k] << (7 - k) for k in range(8)) for i in range(0, len(bits), 8)]
    all_cw = data_cw + _rs_ecc(data_cw, ec_len)
    stream = [(cw >> s) & 1 for cw in all_cw for s in range(7, -1, -1)]

    grid = [[None] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def place_finder(r0: int, c0: int):
        for r in range(-1, 8):
            for c in range(-1, 8):
                rr, cc = r0 + r, c0 + c
                if 0 <= rr < size and 0 <= cc < size:
                    reserved[rr][cc] = True
                    if r in (-1, 7) or c in (-1, 7):
                        grid[rr][cc] = 0
                    elif r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4):
                        grid[rr][cc] = 1
                    else:
                        grid[rr][cc] = 0

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    for ar in align:
        for r in range(-2, 3):
            for c in range(-2, 3):
                reserved[ar + r][ar + c] = True
                grid[ar + r][ar + c] = 1 if max(abs(r), abs(c)) in (0, 2) else 0

    for i in range(8, size - 8):
        reserved[6][i] = reserved[i][6] = True
        grid[6][i] = grid[i][6] = 1 if i % 2 == 0 else 0

    # Reserve format info + dark module
    for i in range(9):
        if i != 6:
            reserved[8][i] = reserved[i][8] = True
    for i in range(size - 8, size):
        reserved[8][i] = True
    for i in range(size - 7, size):
        reserved[i][8] = True
    reserved[size - 8][8] = True
    grid[size - 8][8] = 1

    # Place data bits (mask 0: (r + c) % 2 == 0)
    bit_i = 0
    col = size - 1
    up = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for r in rows:
            for c in (col, col - 1):
                if not reserved[r][c]:
                    bit = stream[bit_i] if bit_i < len(stream) else 0
                    bit_i += 1
                    grid[r][c] = bit ^ (1 if (r + c) % 2 == 0 else 0)
        col -= 2
        up = not up

    # Format info for ECC-L (01), Mask 0 (000) -> 0x77C4
    fmt = 0x77C4
    for i in range(6):
        b = (fmt >> (14 - i)) & 1
        grid[8][i] = b
        grid[size - 1 - i][8] = b
    grid[8][7] = (fmt >> 8) & 1
    grid[size - 7][8] = (fmt >> 8) & 1
    grid[8][8] = (fmt >> 7) & 1
    grid[8][size - 8] = (fmt >> 7) & 1
    for i in range(7):
        b = (fmt >> (6 - i)) & 1
        grid[8][size - 7 + i] = b
        grid[6 - i if i > 0 else 7][8] = b

    return [[int(cell or 0) for cell in row] for row in grid]


def _bits_to_rects(bits: list[int], start_x: int, y: int, height: int, bar_width: int) -> list[str]:
    rects = []
    i = 0
    n = len(bits)
    while i < n:
        if bits[i]:
            j = i + 1
            while j < n and bits[j]:
                j += 1
            rects.append(f'<rect x="{start_x + i * bar_width}" y="{y}" width="{(j - i) * bar_width}" height="{height}"/>')
            i = j
        else:
            i += 1
    return rects


def render_barcode_svg(
    text: str,
    barcode_type: str = "code128",
    *,
    show_number: bool = True,
    height: int = 52,
    bar_width: int = 2,
    stretch_1d: bool = False,
) -> str:
    """Render crisp vector SVG for Code 128, EAN-13, EAN-8, UPC-A, or QR Code."""
    clean = (text or "").strip()
    if not clean:
        return ""

    if barcode_type == "qr":
        matrix = qr_matrix(clean)
        m_size = len(matrix)
        cell = max(2, bar_width)
        quiet = 2 * cell
        dim = m_size * cell + 2 * quiet
        rects = [
            f'<rect x="{quiet + c * cell}" y="{quiet + r * cell}" width="{cell}" height="{cell}"/>'
            for r, row in enumerate(matrix)
            for c, val in enumerate(row)
            if val
        ]
        label = escape(clean)
        text_h = 16 if show_number else 0
        total_h = dim + text_h
        txt = (
            f'<text x="{dim / 2:.1f}" y="{dim + 12}" text-anchor="middle" '
            f'font-family="ui-monospace, monospace" font-size="11" fill="#000000">{label}</text>'
            if show_number else ""
        )
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {total_h}" '
            f'width="{dim}" height="{total_h}" preserveAspectRatio="xMidYMid meet" '
            f'role="img" aria-label="QR {label}">'
            f'<rect width="100%" height="100%" fill="#ffffff"/>'
            f'<g fill="#000000" shape-rendering="crispEdges">{"".join(rects)}</g>{txt}</svg>'
        )

    bits = barcode_bits(clean, barcode_type)
    if not bits:
        return ""
    quiet = 8 * bar_width
    total_width = len(bits) * bar_width + 2 * quiet
    top_pad = 0 if stretch_1d else 4
    text_h = 20 if show_number else (0 if stretch_1d else 4)
    total_height = height + top_pad + text_h
    rects = _bits_to_rects(bits, quiet, top_pad, height, bar_width)
    label = escape(clean)
    aspect = "none" if stretch_1d else "xMidYMid meet"
    txt = (
        f'<text x="{total_width / 2:.1f}" y="{height + 19}" text-anchor="middle" '
        f'font-family="ui-monospace, monospace" font-size="13" fill="#000000">{label}</text>'
        if show_number else ""
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total_width} {total_height}" '
        f'width="{total_width}" height="{total_height}" preserveAspectRatio="{aspect}" '
        f'role="img" aria-label="Barcode {label}">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<g fill="#000000">{"".join(rects)}</g>{txt}</svg>'
    )


def code128b_svg(text: str, height: int = 56, bar_width: int = 2) -> str:
    return render_barcode_svg(text, "code128", show_number=True, height=height, bar_width=bar_width)


def barcode_layout_metrics(
    text: str,
    barcode_type: str = "code128",
    *,
    label_width_mm: float = 50.0,
    label_height_mm: float = 30.0,
    dpi: int = 203,
    barcode_width_mm: float | None = None,
    barcode_height_mm: float = 9.0,
    scale_pct: float = 100.0,
    quiet_left_mm: float | None = None,
    quiet_right_mm: float | None = None,
    preferred_quiet: int = 10,
) -> dict:
    """Compute exact integer printer-dot geometry and quiet zones for crisp thermal printing."""
    clean = (text or "").strip()
    dpi = max(150, min(600, int(dpi or 203)))
    dots_per_mm = dpi / 25.4
    w_mm = max(15.0, float(label_width_mm or 50.0))
    h_mm = max(10.0, float(label_height_mm or 30.0))
    scale = max(50.0, min(200.0, float(scale_pct or 100.0))) / 100.0
    eff_height_mm = round(max(4.0, float(barcode_height_mm or 9.0) * scale), 2)
    bar_height_dots = max(16, round(eff_height_mm * dots_per_mm))
    label_dots_w = round(w_mm * dots_per_mm)
    side_pad_mm = 1.5 if w_mm >= 38 else 1.0
    max_label_dots = max(24, int((w_mm - 2 * side_pad_mm) * dots_per_mm))

    if barcode_type == "qr":
        mat = qr_matrix(clean) if clean else []
        m_size = len(mat) or 21
        q_l_dots = max(2, round(float(quiet_left_mm) * dots_per_mm)) if quiet_left_mm is not None else 0
        q_r_dots = max(2, round(float(quiet_right_mm) * dots_per_mm)) if quiet_right_mm is not None else 0
        quiet = 2
        total = m_size + 2 * quiet
        req_w = float(barcode_width_mm or 0) * scale
        budget_dots = min(label_dots_w, round(req_w * dots_per_mm)) if req_w > 0 else max_label_dots
        cell_dots = max(1, (budget_dots - q_l_dots - q_r_dots) // m_size) if (q_l_dots or q_r_dots) else max(1, budget_dots // total)
        l_dots = q_l_dots or (quiet * cell_dots)
        r_dots = q_r_dots or (quiet * cell_dots)
        w_dots = m_size * cell_dots + l_dots + r_dots
        actual_w_mm = round(w_dots / dots_per_mm, 2)
        warnings = []
        if req_w > w_mm:
            warnings.append(f"Barcode width ({req_w:.1f}mm) exceeds label width ({w_mm:g}mm).")
        if cell_dots < 2:
            warnings.append(f"QR module width ({round(cell_dots / dots_per_mm, 3)}mm) is too small at {dpi} DPI.")
        if eff_height_mm > max(4.0, h_mm - 3.5):
            warnings.append(f"Barcode height ({eff_height_mm:.1f}mm) exceeds usable label height ({max(4.0, h_mm - 3.5):.1f}mm).")
        return {
            "kind": "qr",
            "dpi": dpi,
            "data_modules": m_size,
            "quiet_modules": quiet,
            "total_modules": total,
            "module_dots": cell_dots,
            "module_mm": round(cell_dots / dots_per_mm, 3),
            "left_quiet_dots": l_dots,
            "right_quiet_dots": r_dots,
            "left_quiet_mm": round(l_dots / dots_per_mm, 2),
            "right_quiet_mm": round(r_dots / dots_per_mm, 2),
            "quiet_mm": round(min(l_dots, r_dots) / dots_per_mm, 2),
            "bar_height_dots": min(w_dots, bar_height_dots),
            "height_mm": eff_height_mm,
            "width_dots": w_dots,
            "width_mm": actual_w_mm,
            "fit_ok": len(warnings) == 0,
            "fit_warning": " ".join(warnings),
            "bits": [],
        }

    bits = barcode_bits(clean, barcode_type) if clean else []
    data_mod = len(bits)
    if not data_mod:
        return {
            "kind": "1d", "dpi": dpi, "data_modules": 0, "quiet_modules": 0, "total_modules": 0,
            "module_dots": 0, "module_mm": 0.0, "left_quiet_dots": 0, "right_quiet_dots": 0,
            "left_quiet_mm": 0.0, "right_quiet_mm": 0.0, "quiet_mm": 0.0,
            "bar_height_dots": bar_height_dots, "height_mm": eff_height_mm,
            "width_dots": 0, "width_mm": 0.0, "fit_ok": False, "fit_warning": "No barcode data to render.", "bits": [],
        }

    req_w_mm = float(barcode_width_mm or 0) * scale
    has_explicit_quiet = quiet_left_mm is not None or quiet_right_mm is not None
    q_l_dots = max(0, round((float(quiet_left_mm) if quiet_left_mm is not None else 2.5) * dots_per_mm))
    q_r_dots = max(0, round((float(quiet_right_mm) if quiet_right_mm is not None else 2.5) * dots_per_mm))

    warnings = []
    if req_w_mm > w_mm:
        warnings.append(f"Requested barcode width ({req_w_mm:.1f}mm) exceeds label width ({w_mm:g}mm).")

    if req_w_mm > 0:
        # Target width explicitly chosen: calculate integer printer dots that fit without horizontal stretching
        budget_dots = min(label_dots_w, round(req_w_mm * dots_per_mm))
        if has_explicit_quiet:
            avail_bar_dots = budget_dots - q_l_dots - q_r_dots
            best_dots = avail_bar_dots // data_mod if avail_bar_dots > 0 else 0
            left_dots, right_dots = q_l_dots, q_r_dots
            best_quiet = min(left_dots, right_dots) // max(1, best_dots) if best_dots else 0
        else:
            best_dots = max(0, budget_dots // (data_mod + 14))
            best_quiet = 10 if (best_dots and best_dots * (data_mod + 20) <= budget_dots) else 7
            left_dots = right_dots = best_quiet * max(1, best_dots)
    elif has_explicit_quiet:
        # Auto width inside label margins with explicit Left/Right quiet zones
        avail_bar_dots = max_label_dots - q_l_dots - q_r_dots
        raw_dots = avail_bar_dots // data_mod if avail_bar_dots > 0 else 0
        base_dots = min(raw_dots, 4 if dpi <= 240 else 6)
        if scale != 1.0 and base_dots >= 1:
            scaled_dots = max(1, round(base_dots * scale))
            if scaled_dots * data_mod + q_l_dots + q_r_dots <= label_dots_w:
                best_dots = scaled_dots
            else:
                best_dots = scaled_dots
                warnings.append(
                    f"Scale ({int(scale * 100)}%) needs {round((scaled_dots * data_mod + q_l_dots + q_r_dots) / dots_per_mm, 1)}mm, "
                    f"which exceeds {w_mm:g}mm label width."
                )
        else:
            best_dots = base_dots
        left_dots, right_dots = q_l_dots, q_r_dots
        best_quiet = min(left_dots, right_dots) // max(1, best_dots) if best_dots else 0
    else:
        # Pure auto-fit mode (backwards compatible)
        best_dots = 1
        best_quiet = 7
        for q in (preferred_quiet, 8, 7):
            cand = max_label_dots // (data_mod + 2 * q)
            if cand >= 2:
                best_dots = cand
                best_quiet = q
                break
        else:
            best_dots = max(1, max_label_dots // (data_mod + 2 * 7))
            best_quiet = 7
        best_dots = min(best_dots, 4 if dpi <= 240 else 6)
        if scale != 1.0:
            best_dots = max(1, round(best_dots * scale))
        left_dots = right_dots = best_quiet * best_dots

    eff_dots = max(1, best_dots)
    width_dots = data_mod * eff_dots + left_dots + right_dots
    total_mod = data_mod + round((left_dots + right_dots) / eff_dots)
    module_mm = round(eff_dots / dots_per_mm, 3)
    left_q_mm = round(left_dots / dots_per_mm, 2)
    right_q_mm = round(right_dots / dots_per_mm, 2)
    actual_w_mm = round(width_dots / dots_per_mm, 2)

    min_dots = 2 if dpi <= 240 else 1
    if best_dots < min_dots:
        min_req_w = round((data_mod * min_dots + max(left_dots, 7 * min_dots) + max(right_dots, 7 * min_dots)) / dots_per_mm, 1)
        warnings.append(
            f"Requested width ({req_w_mm or w_mm:.1f}mm) leaves {best_dots} dot(s)/bar at {dpi} DPI "
            f"(>= {min_dots} dots / {round(min_dots / dots_per_mm, 3)}mm needed to prevent bar merging). "
            f"Minimum needed: {min_req_w}mm."
        )
    elif best_dots >= min_dots:
        min_q_dots = 7 * eff_dots
        if left_dots < min_q_dots or right_dots < min_q_dots:
            min_q_mm = round(min_q_dots / dots_per_mm, 2)
            warnings.append(
                f"Quiet zone (L: {left_q_mm}mm, R: {right_q_mm}mm) is below 7× module width ({min_q_mm}mm) and may cause missed scans."
            )
    if width_dots > label_dots_w:
        warnings.append(f"Total barcode width ({actual_w_mm}mm) exceeds label width ({w_mm:g}mm).")
    if eff_height_mm > max(4.0, h_mm - 3.5):
        warnings.append(f"Barcode height ({eff_height_mm:.1f}mm) exceeds usable label height ({max(4.0, h_mm - 3.5):.1f}mm).")

    return {
        "kind": "1d",
        "dpi": dpi,
        "data_modules": data_mod,
        "quiet_modules": best_quiet,
        "total_modules": total_mod,
        "module_dots": eff_dots,
        "module_mm": module_mm,
        "left_quiet_dots": left_dots,
        "right_quiet_dots": right_dots,
        "left_quiet_mm": left_q_mm,
        "right_quiet_mm": right_q_mm,
        "quiet_mm": round(min(left_q_mm, right_q_mm), 2),
        "bar_height_dots": bar_height_dots,
        "height_mm": eff_height_mm,
        "width_dots": width_dots,
        "width_mm": actual_w_mm,
        "fit_ok": len(warnings) == 0,
        "fit_warning": " ".join(warnings),
        "bits": bits,
    }


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)


def render_barcode_png_data_url(
    text: str,
    barcode_type: str = "code128",
    *,
    module_dots: int = 2,
    quiet_modules: int = 10,
    left_quiet_dots: int | None = None,
    right_quiet_dots: int | None = None,
    bar_height_dots: int = 64,
) -> str:
    """Render an unblurred, 100% pure #000000/#FFFFFF PNG at exact integer printer dots."""
    clean = (text or "").strip()
    if not clean:
        return ""
    md = max(1, int(module_dots or 2))

    if barcode_type == "qr":
        mat = qr_matrix(clean)
        q = max(2, int(quiet_modules or 2))
        dim = (len(mat) + 2 * q) * md
        rows_bytes = bytearray()
        white_row = b"\x00" + (b"\xff" * dim)
        for _ in range(q * md):
            rows_bytes.extend(white_row)
        for row in mat:
            line = bytearray(b"\x00" + (b"\xff" * (q * md)))
            for val in row:
                line.extend((b"\x00" if val else b"\xff") * md)
            line.extend(b"\xff" * (q * md))
            for _ in range(md):
                rows_bytes.extend(line)
        for _ in range(q * md):
            rows_bytes.extend(white_row)
        w, h = dim, dim
    else:
        bits = barcode_bits(clean, barcode_type)
        if not bits:
            return ""
        q = max(7, int(quiet_modules or 10))
        lq = max(0, int(left_quiet_dots)) if left_quiet_dots is not None else q * md
        rq = max(0, int(right_quiet_dots)) if right_quiet_dots is not None else q * md
        w = len(bits) * md + lq + rq
        h = max(16, int(bar_height_dots or 64))
        line = bytearray(b"\x00" + (b"\xff" * lq))
        for b in bits:
            line.extend((b"\x00" if b else b"\xff") * md)
        line.extend(b"\xff" * rq)
        rows_bytes = bytes(line) * h

    ihdr = struct.pack("!IIBBBBB", w, h, 8, 0, 0, 0, 0)
    idat = zlib.compress(bytes(rows_bytes), level=6)
    png = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")
