"""Phone validation. Live mode uses Twilio Lookup v2 (basic validation is free).
LOOKUP_LINE_TYPE=true also drops landlines using Line Type Intelligence (paid, about $0.008 per number)."""
import logging

from wbl import config

log = logging.getLogger("wbl.lookup")


def validate(phone: str) -> tuple[bool, str]:
    if config.lookup_mode() != "live":
        ok = phone.startswith("+1") and len(phone) == 12
        return ok, "format check only (lookup skipped: dry-run or LOOKUP_MODE=format)"
    from twilio.rest import Client

    client = Client(config.env("TWILIO_ACCOUNT_SID"), config.env("TWILIO_AUTH_TOKEN"))
    line_type = config.env_bool("LOOKUP_LINE_TYPE", False)
    try:
        if line_type:
            res = client.lookups.v2.phone_numbers(phone).fetch(fields="line_type_intelligence")
        else:
            res = client.lookups.v2.phone_numbers(phone).fetch()
    except Exception as exc:
        log.warning("Lookup failed for %s: %s", phone, exc)
        return False, f"lookup error: {exc}"[:200]
    if not res.valid:
        return False, f"invalid: {', '.join(res.validation_errors or [])}"
    if line_type:
        lt = (res.line_type_intelligence or {}).get("type")
        if lt in ("landline", "fixedVoip", "tollFree", "pager", "voicemail"):
            return False, f"not textable: {lt}"
    return True, "twilio lookup valid"
