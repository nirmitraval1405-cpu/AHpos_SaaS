import re
import secrets

# Official Indian GST State / UT Codes (code, name, is_ut_without_legislature)
INDIAN_STATES = [
    ("01", "Jammu & Kashmir", False),
    ("02", "Himachal Pradesh", False),
    ("03", "Punjab", False),
    ("04", "Chandigarh", True),
    ("05", "Uttarakhand", False),
    ("06", "Haryana", False),
    ("07", "Delhi", False),
    ("08", "Rajasthan", False),
    ("09", "Uttar Pradesh", False),
    ("10", "Bihar", False),
    ("11", "Sikkim", False),
    ("12", "Arunachal Pradesh", False),
    ("13", "Nagaland", False),
    ("14", "Manipur", False),
    ("15", "Mizoram", False),
    ("16", "Tripura", False),
    ("17", "Meghalaya", False),
    ("18", "Assam", False),
    ("19", "West Bengal", False),
    ("20", "Jharkhand", False),
    ("21", "Odisha", False),
    ("22", "Chhattisgarh", False),
    ("23", "Madhya Pradesh", False),
    ("24", "Gujarat", False),
    ("26", "Dadra & Nagar Haveli and Daman & Diu", True),
    ("27", "Maharashtra", False),
    ("29", "Karnataka", False),
    ("30", "Goa", False),
    ("31", "Lakshadweep", True),
    ("32", "Kerala", False),
    ("33", "Tamil Nadu", False),
    ("34", "Puducherry", False),
    ("35", "Andaman & Nicobar Islands", True),
    ("36", "Telangana", False),
    ("37", "Andhra Pradesh", False),
    ("38", "Ladakh", True),
    ("97", "Other Territory", True),
]

STATE_BY_CODE = {code: (name, is_ut) for code, name, is_ut in INDIAN_STATES}
STATE_BY_NAME = {name.lower(): code for code, name, _ in INDIAN_STATES}
STATE_CHOICES = [("", "— Select State —")] + [(code, f"{code} - {name}") for code, name, _ in INDIAN_STATES]

GSTIN_REGEX = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
_GSTIN_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin_checksum(prefix14: str) -> str:
    """Compute Indian GSTIN 15th check digit using Mod-36 weighted algorithm."""
    factor = 1
    total = 0
    modulus = len(_GSTIN_CHARS)
    for ch in prefix14:
        code_point = _GSTIN_CHARS.index(ch)
        product = factor * code_point
        factor = 2 if factor == 1 else 1
        total += (product // modulus) + (product % modulus)
    check_code_point = (modulus - (total % modulus)) % modulus
    return _GSTIN_CHARS[check_code_point]


def make_valid_gstin(prefix14: str) -> str:
    clean = (prefix14 or "").strip().upper()[:14]
    return clean + gstin_checksum(clean)


def validate_gstin(gstin: str) -> tuple[bool, dict]:
    """Validate GSTIN format & checksum ONLY (does not query GSTN portal for live registration status)."""
    clean = (gstin or "").strip().upper()
    if not clean:
        return False, {"error": "GSTIN cannot be empty."}
    if not GSTIN_REGEX.match(clean):
        return False, {
            "error": "Invalid GSTIN format. Expected 15 characters: SS + PAN(10) + Entity + Z + Checksum."
        }
    state_code = clean[:2]
    if state_code not in STATE_BY_CODE:
        return False, {"error": f"Unknown Indian state code '{state_code}' in GSTIN."}
    expected = gstin_checksum(clean[:14])
    if clean[14] != expected:
        return False, {
            "error": f"Invalid GSTIN checksum digit '{clean[14]}' (expected '{expected}'). Format check failed."
        }
    state_name, is_ut = STATE_BY_CODE[state_code]
    return True, {
        "gstin": clean,
        "state_code": state_code,
        "state_name": state_name,
        "is_ut": is_ut,
        "pan": clean[2:12],
        "note": "Format and checksum verified locally (does not verify live GSTN active registration status).",
    }


def resolve_state_code(state_code: str = "", state_name: str = "", gstin: str = "") -> tuple[str, str]:
    clean_gstin = (gstin or "").strip().upper()
    if len(clean_gstin) >= 2 and clean_gstin[:2] in STATE_BY_CODE:
        sc = clean_gstin[:2]
        return sc, STATE_BY_CODE[sc][0]
    sc = (state_code or "").strip().zfill(2) if (state_code or "").strip().isdigit() else ""
    if sc in STATE_BY_CODE:
        return sc, STATE_BY_CODE[sc][0]
    sn = (state_name or "").strip().lower()
    if sn in STATE_BY_NAME:
        sc = STATE_BY_NAME[sn]
        return sc, STATE_BY_CODE[sc][0]
    # Fuzzy startswith match for user-typed state names like "Gujarat"
    for k_name, k_code in STATE_BY_NAME.items():
        if sn and (sn in k_name or k_name in sn):
            return k_code, STATE_BY_CODE[k_code][0]
    return "", (state_name or "").strip()
