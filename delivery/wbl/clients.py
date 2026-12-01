"""Client onboarding from a TOML config file, client edits, and open appointment slots."""
import tomllib
from pathlib import Path

from wbl import clock
from wbl.phone import normalize_us

OPT_OUT_LINE = "Reply STOP to opt out."
EDITABLE = ("company_name", "trade", "owner_name", "owner_email", "office_email", "office_sms",
            "twilio_number", "messaging_service_sid", "a2p_brand_id", "a2p_campaign_id")
PHONE_FIELDS = ("office_sms", "twilio_number")
OFFER_FIELDS = ("offer_text", "visit_price", "visit_includes", "visit_duration",
                "first_text_template", "followup_text_template")


class ConfigError(Exception):
    pass


def validate_templates(first: str, followup: str) -> None:
    for name, tpl in (("first_text", first), ("followup_text", followup)):
        if "{company}" not in tpl:
            raise ConfigError(f"{name} must include {{company}} so the text goes out in the company's name")
        try:
            tpl.format(first_name="Pat", company="X")
        except (KeyError, IndexError) as exc:
            raise ConfigError(f"{name} uses an unknown placeholder: {exc}. Allowed: {{first_name}}, {{company}}")
    if OPT_OUT_LINE.lower() not in first.lower():
        raise ConfigError(f'first_text must include the opt-out line "{OPT_OUT_LINE}"')


def _clean(fields: dict) -> dict:
    out = {}
    for key, value in fields.items():
        value = str(value).strip()
        if key in PHONE_FIELDS:
            norm = normalize_us(value)
            if not norm:
                raise ConfigError(f"{key} is not a valid US phone number: {value!r}")
            value = norm
        out[key] = value
    return out


def onboard_from_file(conn, path: Path) -> int:
    """Create or update a client from a TOML file. Returns the client id."""
    data = tomllib.loads(Path(path).read_text())
    client = data.get("client", {})
    offer = data.get("offer", {})
    a2p = data.get("a2p", {})
    required = ("slug", "company_name", "owner_email", "office_email", "office_sms", "twilio_number")
    missing = [k for k in required if not client.get(k)]
    missing += [f"offer.{k}" for k in OFFER_FIELDS if not offer.get(k)]
    if missing:
        raise ConfigError("Missing fields: " + ", ".join(missing))
    validate_templates(offer["first_text_template"], offer["followup_text_template"])
    fields = _clean({k: client[k] for k in EDITABLE if k in client})
    fields.setdefault("trade", "HVAC")
    fields.setdefault("owner_name", "")
    fields.update({k: str(offer[k]).strip() for k in OFFER_FIELDS})
    fields["messaging_service_sid"] = str(a2p.get("messaging_service_sid", client.get("messaging_service_sid", "")))
    fields["a2p_brand_id"] = str(a2p.get("brand_id", ""))
    fields["a2p_campaign_id"] = str(a2p.get("campaign_id", ""))
    now = clock.iso(clock.now())
    existing = conn.execute("SELECT id FROM clients WHERE slug = ?", (client["slug"],)).fetchone()
    if existing:
        sets = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(f"UPDATE clients SET {sets}, updated_at = ? WHERE id = ?",
                     (*fields.values(), now, existing["id"]))
        client_id = existing["id"]
    else:
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        cur = conn.execute(f"INSERT INTO clients (slug, {cols}, created_at, updated_at) VALUES (?, {marks}, ?, ?)",
                           (client["slug"], *fields.values(), now, now))
        client_id = cur.lastrowid
    for slot in data.get("slots", []):
        add_slot(conn, client_id, slot["start"], slot["end"])
    return client_id


def get_client(conn, ref) -> dict:
    row = conn.execute("SELECT * FROM clients WHERE slug = ? OR CAST(id AS TEXT) = ?", (str(ref), str(ref))).fetchone()
    if row is None:
        raise ConfigError(f"No client {ref!r}")
    return row


def update_client(conn, client_id: int, changes: dict) -> None:
    bad = [k for k in changes if k not in EDITABLE]
    if bad:
        raise ConfigError("Not editable here: " + ", ".join(bad))
    changes = _clean(changes)
    if not changes:
        return
    sets = ", ".join(f"{k} = ?" for k in changes)
    conn.execute(f"UPDATE clients SET {sets}, updated_at = ? WHERE id = ?",
                 (*changes.values(), clock.iso(clock.now()), client_id))


def create_client(conn, fields: dict, offer: dict) -> int:
    """Used by the dashboard. Same validation as onboarding from a file."""
    validate_templates(offer["first_text_template"], offer["followup_text_template"])
    clean = _clean({k: v for k, v in fields.items() if k in EDITABLE})
    for key in ("company_name", "owner_email", "office_email", "office_sms", "twilio_number"):
        if not clean.get(key):
            raise ConfigError(f"{key} is required")
    slug = fields.get("slug") or "".join(ch if ch.isalnum() else "-" for ch in clean["company_name"].lower()).strip("-")
    allf = {**clean, **{k: str(offer[k]).strip() for k in OFFER_FIELDS}}
    now = clock.iso(clock.now())
    cols = ", ".join(allf)
    marks = ", ".join("?" for _ in allf)
    cur = conn.execute(f"INSERT INTO clients (slug, {cols}, created_at, updated_at) VALUES (?, {marks}, ?, ?)",
                       (slug, *allf.values(), now, now))
    return cur.lastrowid


def add_slot(conn, client_id: int, start: str, end: str) -> int | None:
    s, e = clock.parse(str(start)), clock.parse(str(end))
    if e <= s:
        raise ConfigError(f"Slot end must be after start: {start} - {end}")
    cur = conn.execute("""INSERT INTO slots (client_id, start_at, end_at, status, created_at)
                          VALUES (?,?,?, 'open', ?) ON CONFLICT (client_id, start_at) DO NOTHING""",
                       (client_id, s.isoformat(), e.isoformat(), clock.iso(clock.now())))
    return cur.lastrowid if cur.rowcount else None


def remove_slot(conn, client_id: int, slot_id: int) -> None:
    row = conn.execute("SELECT status FROM slots WHERE id = ? AND client_id = ?", (slot_id, client_id)).fetchone()
    if row is None:
        raise ConfigError("No such slot")
    if row["status"] == "taken":
        raise ConfigError("Slot is booked. Cancel or move the appointment first.")
    conn.execute("UPDATE slots SET status = 'removed' WHERE id = ?", (slot_id,))


def open_slots(conn, client_id: int, after=None) -> list:
    after = after or clock.now()
    rows = conn.execute("SELECT * FROM slots WHERE client_id = ? AND status = 'open' ORDER BY start_at",
                        (client_id,)).fetchall()
    return [r for r in rows if clock.parse(r["start_at"]) > after]


def slot_text(slot) -> str:
    return clock.slot_label(clock.parse(slot["start_at"]), clock.parse(slot["end_at"]))
