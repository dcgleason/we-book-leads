"""Campaign lifecycle: build (with list hygiene) -> approval packet -> owner approval -> launch -> tick.

Status flow: draft -> awaiting_approval -> approved -> active <-> paused -> closed
"""
import email
import hashlib
import imaplib
import json
import logging
import re
from datetime import timedelta
from email.header import decode_header

from wbl import clock, config, lookup, messaging
from wbl.clients import ConfigError, get_client, slot_text
from wbl.messaging import SendBlocked

log = logging.getLogger("wbl.campaigns")

APPROVED_RE = re.compile(r"^\s*approved[\s.!]*$", re.IGNORECASE)


class CampaignError(Exception):
    pass


def get_campaign(conn, campaign_id: int):
    row = conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
    if row is None:
        raise CampaignError(f"No campaign {campaign_id}")
    return row


def render(template: str, client, customer) -> str:
    first = (customer["first_name"] or "").strip() or "there"
    return template.format(first_name=first, company=client["company_name"])


# ---------------------------------------------------------------------------------------------- build

def build(conn, client_ref, name: str, planned_start: str, size: int = config.PILOT_SIZE,
          pilot: bool = True) -> int:
    """Pick up to `size` customers after list hygiene, and record every exclusion with its reason."""
    client = get_client(conn, client_ref)
    if pilot and size > config.PILOT_SIZE:
        raise CampaignError(f"Pilot batch is capped at {config.PILOT_SIZE}")
    start = clock.parse(planned_start)
    today = clock.now().date()
    busy = {r["customer_id"] for r in conn.execute(
        """SELECT cc.customer_id FROM campaign_customers cc JOIN campaigns c ON c.id = cc.campaign_id
           WHERE c.client_id = ? AND cc.included = 1 AND c.status IN ('draft','awaiting_approval','approved','active','paused')""",
        (client["id"],))}
    opted = {r["phone"] for r in conn.execute("SELECT phone FROM opt_outs")}
    customers = conn.execute(
        """SELECT * FROM customers WHERE client_id = ?
           ORDER BY CASE WHEN last_service_date = '' THEN 1 ELSE 0 END, last_service_date DESC, id""",
        (client["id"],)).fetchall()

    cur = conn.execute("""INSERT INTO campaigns (client_id, name, is_pilot, status, dry_run, planned_start, created_at)
                          VALUES (?,?,?, 'draft', 1, ?, ?)""",
                       (client["id"], name, int(pilot), start.isoformat(), clock.iso(clock.now())))
    campaign_id = cur.lastrowid
    included = 0
    for cu in customers:
        reason = exclusion_reason(cu, today, opted, busy)
        if not reason:
            if included >= size:
                reason = "over batch size"
            else:
                ok, note = lookup.validate(cu["phone"])
                conn.execute("UPDATE customers SET phone_valid = ?, lookup_note = ? WHERE id = ?",
                             (int(ok), note, cu["id"]))
                if not ok:
                    reason = f"failed phone lookup ({note})"
        if reason == "over batch size":
            continue  # not part of this campaign at all
        conn.execute("""INSERT INTO campaign_customers (campaign_id, customer_id, included, exclusion_reason, state)
                        VALUES (?,?,?,?,?)""",
                     (campaign_id, cu["id"], int(not reason), reason, "pending" if not reason else "skipped"))
        included += 0 if reason else 1
    if included == 0:
        log.warning("Campaign %s has no eligible customers", campaign_id)
    return campaign_id


def exclusion_reason(cu, today, opted, busy) -> str:
    if cu["phone"] in opted:
        return "opted out (STOP)"
    if cu["open_complaint"]:
        return "open complaint"
    if cu["unpaid_invoice"]:
        return "unpaid invoice"
    if cu["serviced_last_30_days"]:
        return "serviced in last 30 days (client flag)"
    if cu["last_service_date"]:
        try:
            from datetime import date
            last = date.fromisoformat(cu["last_service_date"][:10])
            if (today - last).days <= config.RECENT_SERVICE_DAYS:
                return "serviced in last 30 days (service date)"
        except ValueError:
            pass
    if cu["id"] in busy:
        return "already in another open campaign"
    return ""


# --------------------------------------------------------------------------------------------- packet

def packet_content(conn, campaign) -> tuple[str, str]:
    """Returns (packet_text, hash). The hash covers every item the owner approves."""
    client = conn.execute("SELECT * FROM clients WHERE id = ?", (campaign["client_id"],)).fetchone()
    rows = conn.execute(
        """SELECT cu.*, cc.included, cc.exclusion_reason FROM campaign_customers cc
           JOIN customers cu ON cu.id = cc.customer_id WHERE cc.campaign_id = ? ORDER BY cu.id""",
        (campaign["id"],)).fetchall()
    inc = [r for r in rows if r["included"]]
    excl = {}
    for r in rows:
        if not r["included"]:
            excl[r["exclusion_reason"]] = excl.get(r["exclusion_reason"], 0) + 1
    sample = inc[0] if inc else {"first_name": "Pat"}
    start = clock.next_window_open(clock.parse(campaign["planned_start"]))
    first_exact = render(client["first_text_template"], client, sample)
    follow_exact = render(client["followup_text_template"], client, sample)
    names = ", ".join(f"{r['first_name']} {r['last_name'][:1]}.".strip() for r in inc[:25])
    more = f" and {len(inc) - 25} more" if len(inc) > 25 else ""
    pilot_line = (f"Free pilot: appointments booked from this group within {config.PILOT_FREE_DAYS} days of the send "
                  f"are free. After that, ${config.PRICE_PER_KEPT} per kept appointment."
                  if campaign["is_pilot"] else f"Pricing: ${config.PRICE_PER_KEPT} per kept appointment.")
    excl_lines = "\n".join(f"  - {reason}: {n}" for reason, n in sorted(excl.items())) or "  - none"
    text = f"""APPROVAL PACKET - {client['company_name']} - campaign #{campaign['id']} ({campaign['name']})

Nothing will be sent until you reply to this email with the single word: Approved

1) FIRST TEXT (exact wording; {{first_name}} is replaced with each customer's first name)
Template: {client['first_text_template']}
Example:  {first_exact}

2) FOLLOW-UP TEXT (sent once, 3 days later, only to people who never replied)
Template: {client['followup_text_template']}
Example:  {follow_exact}

3) OFFER WORDING
{client['offer_text']}
Visit price: {client['visit_price']}
What the visit includes: {client['visit_includes']}
How long it takes: {client['visit_duration']}

4) SEND SCHEDULE
First texts start: {start.strftime('%A %B %d, %Y at %I:%M %p')} Eastern
Send window: 10 AM to 7 PM Eastern, Monday-Saturday. Never on Sundays.
Batch limit: at most {config.DAILY_CAP_PER_CLIENT} texts per day.
Follow-up: 3 days after the first text, only if the customer never replied.
Each customer gets at most 2 texts from this campaign. STOP is honored immediately and permanently.
Texts go out from {client['twilio_number']} in the name "{client['company_name']}".
If a customer asks, the texter says it is an AI concierge working for {client['company_name']}.
Anything outside booking (no heat/cooling, leaks, complaints, billing, warranty, quotes, technical
questions, or asking for a person) goes to your office at {client['office_email']} / {client['office_sms']}.
Gas smell or CO alarm messages get an immediate "leave the home and call 911 or the gas company" reply
and an urgent alert to your office.
{pilot_line}

5) WHO IS ON THE LIST
Customers reviewed: {len(rows)}
Will be texted: {len(inc)}
Excluded:
{excl_lines}
Customers to be texted: {names}{more}
"""
    payload = json.dumps({
        "first": client["first_text_template"], "followup": client["followup_text_template"],
        "offer": [client[k] for k in ("offer_text", "visit_price", "visit_includes", "visit_duration")],
        "company": client["company_name"], "from": client["twilio_number"],
        "start": start.isoformat(), "pilot": campaign["is_pilot"],
        "customers": [r["id"] for r in inc],
    }, sort_keys=True)
    return text, hashlib.sha256(payload.encode()).hexdigest()


def send_packet(conn, campaign_id: int) -> str:
    campaign = get_campaign(conn, campaign_id)
    if campaign["status"] not in ("draft", "awaiting_approval", "approved"):
        raise CampaignError(f"Campaign is {campaign['status']}; packets are for campaigns not yet launched")
    client = conn.execute("SELECT * FROM clients WHERE id = ?", (campaign["client_id"],)).fetchone()
    text, digest = packet_content(conn, campaign)
    token = packet_token(campaign_id, digest)
    subject = f"Approval needed: {client['company_name']} text campaign [{token}]"
    body = (f"Hi {client['owner_name'] or 'there'},\n\n{text}\n"
            f"To approve, reply to this email with the single word: Approved\n"
            f"Any change to the texts, offer, schedule or list needs a new packet and a new approval.\n\n"
            f"Reference: {token}\n")
    messaging.send_email(conn, to_addr=client["owner_email"], subject=subject, body=body,
                         client_id=client["id"], campaign_id=campaign_id)
    conn.execute("""UPDATE campaigns SET status='awaiting_approval', packet_hash=?, packet_text=?, packet_sent_at=?
                    WHERE id=?""", (digest, text, clock.iso(clock.now()), campaign_id))
    return token


def packet_token(campaign_id: int, digest: str) -> str:
    return f"WBL-{campaign_id}-{digest[:10]}"


def approval_status(conn, campaign) -> str:
    """'approved', 'stale' (approved an older packet), or 'none'."""
    if not campaign["packet_hash"]:
        return "none"
    rows = conn.execute("SELECT packet_hash FROM approvals WHERE campaign_id = ?", (campaign["id"],)).fetchall()
    if any(r["packet_hash"] == campaign["packet_hash"] for r in rows):
        # Also confirm the current client/list state still matches what was approved.
        _, current = packet_content(conn, campaign)
        return "approved" if current == campaign["packet_hash"] else "stale"
    return "stale" if rows else "none"


def record_approval(conn, campaign_id: int, from_addr: str, text: str, method: str) -> None:
    campaign = get_campaign(conn, campaign_id)
    client = conn.execute("SELECT * FROM clients WHERE id = ?", (campaign["client_id"],)).fetchone()
    if not campaign["packet_hash"]:
        raise CampaignError("No packet has been sent for this campaign")
    sender = email.utils.parseaddr(from_addr)[1].lower()
    if sender != client["owner_email"].lower():
        raise CampaignError(f"Approval must come from the owner email on file ({client['owner_email']})")
    first_line = next((ln for ln in text.splitlines() if ln.strip() and not ln.startswith(">")), "")
    if not APPROVED_RE.match(first_line):
        raise CampaignError('Reply is not an approval. The owner must reply with the word "Approved".')
    _, current = packet_content(conn, campaign)
    if current != campaign["packet_hash"]:
        raise CampaignError("The texts, offer, schedule or list changed after the packet was sent. Send a new packet.")
    conn.execute("""INSERT INTO approvals (campaign_id, packet_hash, approved_by, raw_text, method, received_at)
                    VALUES (?,?,?,?,?,?)""",
                 (campaign_id, campaign["packet_hash"], sender, text[:2000], method, clock.iso(clock.now())))
    if campaign["status"] == "awaiting_approval":
        conn.execute("UPDATE campaigns SET status='approved' WHERE id=?", (campaign_id,))


def check_approval_inbox(conn) -> list[str]:
    """Read owner replies over IMAP and record approvals. Needs IMAP_HOST/IMAP_USER/IMAP_PASSWORD."""
    host = config.env("IMAP_HOST")
    if not host:
        return []
    results = []
    with imaplib.IMAP4_SSL(host) as imap:
        imap.login(config.env("IMAP_USER"), config.env("IMAP_PASSWORD"))
        imap.select("INBOX")
        _, data = imap.search(None, '(UNSEEN SUBJECT "WBL-")')
        for num in data[0].split():
            _, parts = imap.fetch(num, "(RFC822)")
            msg = email.message_from_bytes(parts[0][1])
            subject = "".join(
                (s.decode(enc or "utf-8") if isinstance(s, bytes) else s) for s, enc in decode_header(msg["Subject"] or ""))
            m = re.search(r"WBL-(\d+)-([0-9a-f]{10})", subject)
            if not m:
                continue
            campaign_id = int(m.group(1))
            body = _plain_body(msg)
            try:
                campaign = get_campaign(conn, campaign_id)
                if not campaign["packet_hash"].startswith(m.group(2)):
                    raise CampaignError("reply is for an older packet")
                record_approval(conn, campaign_id, msg["From"] or "", body, "imap")
                results.append(f"campaign {campaign_id}: approved by {msg['From']}")
            except CampaignError as exc:
                results.append(f"campaign {campaign_id}: not approved ({exc})")
    return results


def _plain_body(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                return part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
        return ""
    return msg.get_payload(decode=True).decode(msg.get_content_charset() or "utf-8", "replace")


# --------------------------------------------------------------------------------------------- launch

def launch(conn, campaign_id: int) -> None:
    campaign = get_campaign(conn, campaign_id)
    if campaign["status"] not in ("approved",):
        raise CampaignError(f"Campaign is {campaign['status']}. It must be approved by the owner before launch.")
    status = approval_status(conn, campaign)
    if status != "approved":
        raise CampaignError(f"Approval gate: {status}. Send a packet and record the owner's 'Approved' reply.")
    conn.execute("UPDATE campaigns SET status='active', launched_at=? WHERE id=?",
                 (clock.iso(clock.now()), campaign_id))


def set_paused(conn, campaign_id: int, paused: bool) -> None:
    campaign = get_campaign(conn, campaign_id)
    if paused and campaign["status"] == "active":
        conn.execute("UPDATE campaigns SET status='paused' WHERE id=?", (campaign_id,))
    elif not paused and campaign["status"] == "paused":
        conn.execute("UPDATE campaigns SET status='active' WHERE id=?", (campaign_id,))
    else:
        raise CampaignError(f"Campaign is {campaign['status']}")


def go_live(conn, campaign_id: int) -> None:
    """Turn off per-campaign dry-run. Real sends still need DRY_RUN=false globally."""
    campaign = get_campaign(conn, campaign_id)
    client = conn.execute("SELECT * FROM clients WHERE id = ?", (campaign["client_id"],)).fetchone()
    if not client["a2p_campaign_id"]:
        raise CampaignError("Client has no A2P 10DLC campaign ID on file. Register first, then `wbl client set`.")
    conn.execute("UPDATE campaigns SET dry_run=0 WHERE id=?", (campaign_id,))


# ----------------------------------------------------------------------------------------------- tick

def tick(conn) -> dict:
    """Run everything that is due. Safe to call every few minutes (cron or `wbl serve`)."""
    from wbl import scorecard

    out = {"initial": 0, "followup": 0, "reminder": 0, "postvisit": 0, "scorecards": 0, "blocked": [], "approvals": []}
    try:
        out["approvals"] = check_approval_inbox(conn)
    except Exception as exc:
        out["blocked"].append(f"approval inbox check failed: {exc}")
    now = clock.now()
    window = clock.in_send_window(now)
    for campaign in conn.execute("SELECT * FROM campaigns WHERE status = 'active'").fetchall():
        client = conn.execute("SELECT * FROM clients WHERE id = ?", (campaign["client_id"],)).fetchone()
        if approval_status(conn, campaign) != "approved":
            # Texts, offer, sender or list changed after approval: stop and ask the owner again.
            conn.execute("UPDATE campaigns SET status='paused' WHERE id=?", (campaign["id"],))
            out["blocked"].append(f"campaign {campaign['id']}: paused, approved packet no longer matches; send a new packet")
            continue
        if window and now >= clock.parse(campaign["planned_start"]):
            _send_initials(conn, campaign, client, out)
            _send_followups(conn, campaign, client, out)
        if window:
            _send_reminders(conn, campaign, client, out)
            _send_postvisits(conn, campaign, client, out)
    for campaign in conn.execute(
            "SELECT * FROM campaigns WHERE first_send_at IS NOT NULL AND scorecard_generated_at IS NULL").fetchall():
        if now >= clock.parse(campaign["first_send_at"]) + timedelta(days=config.PILOT_FREE_DAYS):
            scorecard.generate(conn, campaign["id"], notify=True)
            out["scorecards"] += 1
    return out


def _texted_today(conn, client_id) -> int:
    return conn.execute("""SELECT COUNT(*) FROM messages WHERE client_id=? AND direction='out'
                           AND kind IN ('initial','followup') AND et_date=? AND status <> 'failed'""",
                        (client_id, clock.et_date(clock.now()))).fetchone()[0]


def _still_eligible(conn, customer_id) -> bool:
    """Re-check hygiene at send time; flags can change after the campaign was built."""
    cu = conn.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
    opted = conn.execute("SELECT 1 FROM opt_outs WHERE phone=?", (cu["phone"],)).fetchone()
    return not (opted or cu["open_complaint"] or cu["unpaid_invoice"] or cu["serviced_last_30_days"])


def _send_initials(conn, campaign, client, out):
    pending = conn.execute(
        """SELECT cc.customer_id, cu.first_name FROM campaign_customers cc JOIN customers cu ON cu.id = cc.customer_id
           WHERE cc.campaign_id=? AND cc.included=1 AND cc.state='pending' ORDER BY cc.customer_id""",
        (campaign["id"],)).fetchall()
    for row in pending:
        if _texted_today(conn, client["id"]) >= config.DAILY_CAP_PER_CLIENT:
            out["blocked"].append(f"campaign {campaign['id']}: daily cap reached")
            return
        if not _still_eligible(conn, row["customer_id"]):
            conn.execute("""UPDATE campaign_customers SET state='skipped', exclusion_reason='flag changed before send'
                            WHERE campaign_id=? AND customer_id=?""", (campaign["id"], row["customer_id"]))
            continue
        body = render(client["first_text_template"], client, row)
        try:
            messaging.send_customer_sms(conn, client=client, customer_id=row["customer_id"],
                                        campaign_id=campaign["id"], kind="initial", body=body, require_window=True)
        except SendBlocked as exc:
            out["blocked"].append(f"campaign {campaign['id']} customer {row['customer_id']}: {exc}")
            if "APPROVAL_GATE" in str(exc) or "CAMPAIGN_NOT_ACTIVE" in str(exc) or "DAILY_CAP" in str(exc):
                return
            continue
        except Exception as exc:
            out["blocked"].append(f"campaign {campaign['id']} customer {row['customer_id']}: send failed: {exc}")
            continue
        ts = clock.iso(clock.now())
        conn.execute("""UPDATE campaign_customers SET state='texted', initial_sent_at=?
                        WHERE campaign_id=? AND customer_id=?""", (ts, campaign["id"], row["customer_id"]))
        conn.execute("UPDATE campaigns SET first_send_at=COALESCE(first_send_at, ?), last_initial_sent_at=? WHERE id=?",
                     (ts, ts, campaign["id"]))
        out["initial"] += 1


def _send_followups(conn, campaign, client, out):
    now = clock.now()
    rows = conn.execute(
        """SELECT cc.customer_id, cc.initial_sent_at, cu.first_name FROM campaign_customers cc
           JOIN customers cu ON cu.id = cc.customer_id
           WHERE cc.campaign_id=? AND cc.state='texted' AND cc.first_reply_at IS NULL
             AND cc.followup_sent_at IS NULL AND cc.initial_sent_at IS NOT NULL""",
        (campaign["id"],)).fetchall()
    for row in rows:
        sent = clock.parse(row["initial_sent_at"])
        due = sent + timedelta(days=config.FOLLOWUP_AFTER_DAYS)
        if now < due:
            continue
        if now > sent + timedelta(days=config.FOLLOWUP_LATEST_DAYS):
            conn.execute("""UPDATE campaign_customers SET followup_sent_at='skipped-late'
                            WHERE campaign_id=? AND customer_id=?""", (campaign["id"], row["customer_id"]))
            continue
        if _texted_today(conn, client["id"]) >= config.DAILY_CAP_PER_CLIENT:
            out["blocked"].append(f"campaign {campaign['id']}: daily cap reached (follow-ups wait)")
            return
        if not _still_eligible(conn, row["customer_id"]):
            continue
        body = render(client["followup_text_template"], client, row)
        try:
            messaging.send_customer_sms(conn, client=client, customer_id=row["customer_id"],
                                        campaign_id=campaign["id"], kind="followup", body=body, require_window=True)
        except Exception as exc:
            out["blocked"].append(f"campaign {campaign['id']} customer {row['customer_id']}: {exc}")
            continue
        conn.execute("""UPDATE campaign_customers SET followup_sent_at=? WHERE campaign_id=? AND customer_id=?""",
                     (clock.iso(clock.now()), campaign["id"], row["customer_id"]))
        out["followup"] += 1


def _blocked_thread(conn, campaign_id, customer_id) -> bool:
    row = conn.execute("SELECT state FROM campaign_customers WHERE campaign_id=? AND customer_id=?",
                       (campaign_id, customer_id)).fetchone()
    return row is None or row["state"] in ("escalated", "safety", "opted_out")


def _send_reminders(conn, campaign, client, out):
    now = clock.now()
    rows = conn.execute(
        """SELECT a.*, s.start_at, s.end_at FROM appointments a JOIN slots s ON s.id = a.slot_id
           WHERE a.campaign_id=? AND a.status='booked' AND a.reminder_sent_at IS NULL""",
        (campaign["id"],)).fetchall()
    for appt in rows:
        start = clock.parse(appt["start_at"])
        if start <= now or _blocked_thread(conn, campaign["id"], appt["customer_id"]):
            continue
        # Reminder goes on the last sending day before the appointment (Saturday for a Monday visit).
        day = (start - timedelta(days=1)).date()
        while day.weekday() == config.NO_SEND_WEEKDAY:
            day -= timedelta(days=1)
        if now.date() != day:
            continue
        # Booked less than a day ahead: the booking confirmation is enough. Fewer texts.
        if clock.parse(appt["booked_at"]) > start - timedelta(hours=24):
            conn.execute("UPDATE appointments SET reminder_sent_at='skipped-short-notice' WHERE id=?", (appt["id"],))
            continue
        body = (f"{client['company_name']}: reminder of your visit {clock.slot_label(start, clock.parse(appt['end_at']))}"
                f" at {appt['address']}. Reply here if you need to change the time.")
        try:
            messaging.send_customer_sms(conn, client=client, customer_id=appt["customer_id"], campaign_id=campaign["id"],
                                        kind="reminder", body=body, require_window=True)
        except Exception as exc:
            out["blocked"].append(f"reminder appt {appt['id']}: {exc}")
            continue
        conn.execute("UPDATE appointments SET reminder_sent_at=? WHERE id=?", (clock.iso(now), appt["id"]))
        out["reminder"] += 1


def _send_postvisits(conn, campaign, client, out):
    now = clock.now()
    rows = conn.execute(
        """SELECT a.*, s.end_at FROM appointments a JOIN slots s ON s.id = a.slot_id
           WHERE a.campaign_id=? AND a.status='booked' AND a.postvisit_sent_at IS NULL""",
        (campaign["id"],)).fetchall()
    for appt in rows:
        if now < clock.parse(appt["end_at"]) + timedelta(hours=config.POSTVISIT_DELAY_HOURS):
            continue
        if _blocked_thread(conn, campaign["id"], appt["customer_id"]):
            conn.execute("UPDATE appointments SET status='awaiting_confirmation', postvisit_sent_at='not-sent' WHERE id=?",
                         (appt["id"],))
            continue
        body = (f"{client['company_name']}: did our technician make it out for your visit, and were you home? "
                f"Reply YES or NO.")
        try:
            messaging.send_customer_sms(conn, client=client, customer_id=appt["customer_id"], campaign_id=campaign["id"],
                                        kind="postvisit", body=body, require_window=True)
        except Exception as exc:
            out["blocked"].append(f"post-visit appt {appt['id']}: {exc}")
            continue
        conn.execute("UPDATE appointments SET status='awaiting_confirmation', postvisit_sent_at=? WHERE id=?",
                     (clock.iso(now), appt["id"]))
        out["postvisit"] += 1


# ------------------------------------------------------------------------------------- appointments

def owner_no_show(conn, appointment_id: int, note: str = "") -> str:
    appt = conn.execute("SELECT a.*, s.end_at FROM appointments a JOIN slots s ON s.id=a.slot_id WHERE a.id=?",
                        (appointment_id,)).fetchone()
    if appt is None:
        raise CampaignError("No such appointment")
    if appt["status"] == "cancelled":
        raise CampaignError("Appointment was cancelled")
    late = clock.now() > clock.parse(appt["end_at"]) + timedelta(hours=config.NO_SHOW_REPORT_HOURS)
    conn.execute("""UPDATE appointments SET status='not_kept', resolved_at=?, resolution_source='owner_no_show',
                    notes=? WHERE id=?""", (clock.iso(clock.now()), note, appointment_id))
    return "recorded (reported after the 48-hour window; accepted, so it does not bill)" if late else "recorded"


def appointment_summary(conn, appt) -> str:
    slot = conn.execute("SELECT * FROM slots WHERE id=?", (appt["slot_id"],)).fetchone()
    return slot_text(slot)


__all__ = ["build", "send_packet", "record_approval", "launch", "tick", "set_paused", "go_live",
           "owner_no_show", "approval_status", "CampaignError", "ConfigError"]
