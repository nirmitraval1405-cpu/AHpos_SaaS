import random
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
    values = [ord(ch) - 32 for ch in clean]
    checksum = (_START_B + sum(i * v for i, v in enumerate(values, start=1))) % 103
    bits = []
    for code in [_START_B, *values, checksum]:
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
            f'font-family="ui-monospace, monospace" font-size="11" fill="#0f172a">{label}</text>'
            if show_number else ""
        )
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {total_h}" '
            f'width="{dim}" height="{total_h}" role="img" aria-label="QR {label}">'
            f'<rect width="100%" height="100%" fill="#ffffff"/>'
            f'<g fill="#0f172a">{"".join(rects)}</g>{txt}</svg>'
        )

    bits = barcode_bits(clean, barcode_type)
    if not bits:
        return ""
    quiet = 8 * bar_width
    total_width = len(bits) * bar_width + 2 * quiet
    text_h = 20 if show_number else 6
    total_height = height + 4 + text_h
    rects = _bits_to_rects(bits, quiet, 4, height, bar_width)
    label = escape(clean)
    txt = (
        f'<text x="{total_width / 2:.1f}" y="{height + 19}" text-anchor="middle" '
        f'font-family="ui-monospace, monospace" font-size="13" fill="#0f172a">{label}</text>'
        if show_number else ""
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total_width} {total_height}" '
        f'width="{total_width}" height="{total_height}" role="img" aria-label="Barcode {label}">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<g fill="#0f172a">{"".join(rects)}</g>{txt}</svg>'
    )


def code128b_svg(text: str, height: int = 56, bar_width: int = 2) -> str:
    return render_barcode_svg(text, "code128", show_number=True, height=height, bar_width=bar_width)
