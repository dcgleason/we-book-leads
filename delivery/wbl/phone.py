import re

_DIGITS = re.compile(r"\D+")


def normalize_us(raw: str) -> str | None:
    """Return +1XXXXXXXXXX for a plausible US/NANP number, else None."""
    if not raw:
        return None
    digits = _DIGITS.sub("", raw)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return None
    if digits[0] in "01" or digits[3] in "01":  # NANP area code and exchange can't start with 0/1
        return None
    return "+1" + digits
