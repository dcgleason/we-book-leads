"""Inbound SMS handling. Order of checks (first match wins):

1. Route: destination number -> client, sender number -> customer on that client's list -> latest campaign.
2. Log the inbound message.
3. SAFETY: gas smell / CO alarm -> "leave and call 911 or the gas company", urgent office alert, thread closed.
4. STOP and similar -> permanent global opt-out, no further texts (Twilio sends the carrier-required reply).
5. Closed thread (escalated / safety / opted out) or paused campaign -> no reply.
6. Router (small model): safety backstop, post-visit confirmation, or escalation topics.
7. Agent (strongest model): booking work only, returns a reply plus one action that the code executes.
"""
import logging
import re

from wbl import clock, llm, messaging
from wbl.clients import open_slots, slot_text

log = logging.getLogger("wbl.agent")

# Deterministic and checked first. Errs toward triggering: a false alarm costs one text and one call.
SAFETY_RE = re.compile(
    r"smell(?:s|ing)?\s+(?:of\s+|like\s+)?(?:natural\s+)?gas|gas\s+smell|smell\s+gas|gas\s+leak|leak(?:ing)?\s+gas"
    r"|rotten\s+eggs?|propane\s+smell|smell(?:s|ing)?\s+(?:of\s+|like\s+)?propane"
    r"|carbon\s+mono?xide|\bco\s*2?\s+(?:alarm|detector|monitor)|\bco\b.{0,20}(?:alarm|detector)\s+(?:is\s+)?(?:going|beeping|sounding|chirping)"
    r"|(?:alarm|detector)\s+(?:is\s+)?(?:going off|beeping|sounding).{0,30}\bco\b",
    re.IGNORECASE,
)

# Twilio's standard opt-out keywords as the whole message, plus clear opt-out phrases inside a message.
STOP_WORDS = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit", "revoke", "optout", "opt-out", "opt out",
              "stop all", "remove"}
STOP_PHRASES = re.compile(
    r"\bstop\s+(?:texting|messaging|contacting|sending)|\bunsubscribe\b|remove me|take me off|do\s*n[o']t\s+text"
    r"|don'?t\s+(?:text|message|contact)\s+me|\bopt(?:\s|-)?out\b|lose this number|wrong number",
    re.IGNORECASE,
)


def is_safety(text: str) -> bool:
    return bool(SAFETY_RE.search(text))


def is_stop(text: str) -> bool:
    t = re.sub(r"[^\w\s-]", "", text).strip().lower()
    return t in STOP_WORDS or bool(STOP_PHRASES.search(text))


def _customer_campaign(conn, client_id, customer_id):
    return conn.execute(
        """SELECT c.*, cc.state AS cc_state FROM campaign_customers cc JOIN campaigns c ON c.id = cc.campaign_id
           WHERE c.client_id=? AND cc.customer_id=? AND cc.included=1 AND cc.initial_sent_at IS NOT NULL
           ORDER BY c.id DESC LIMIT 1""", (client_id, customer_id)).fetchone()


def _active_appt(conn, campaign_id, customer_id):
    return conn.execute(
        """SELECT a.*, s.start_at, s.end_at FROM appointments a JOIN slots s ON s.id=a.slot_id
           WHERE a.campaign_id=? AND a.customer_id=? AND a.status IN ('booked','awaiting_confirmation')
           ORDER BY a.id DESC LIMIT 1""", (campaign_id, customer_id)).fetchone()


def _set_state(conn, campaign_id, customer_id, state):
    conn.execute("UPDATE campaign_customers SET state=? WHERE campaign_id=? AND customer_id=?",
                 (state, campaign_id, customer_id))


def _name(customer) -> str:
    return f"{customer['first_name']} {customer['last_name']}".strip() or customer["phone"]


def handle_inbound(conn, to_number: str, from_number: str, body: str, sid: str = "") -> dict:
    body = (body or "").strip()
    client = conn.execute("SELECT * FROM clients WHERE twilio_number=?", (to_number,)).fetchone()
    if client is None:
        messaging.log_inbound(conn, client_id=None, campaign_id=None, customer_id=None, from_number=from_number,
                              to_number=to_number, body=body, sid=sid)
        return {"handling": "unknown_client_number", "reply": None}
    customer = conn.execute("SELECT * FROM customers WHERE client_id=? AND phone=?",
                            (client["id"], from_number)).fetchone()
    campaign = _customer_campaign(conn, client["id"], customer["id"]) if customer else None
    in_id = messaging.log_inbound(conn, client_id=client["id"], campaign_id=campaign["id"] if campaign else None,
                                  customer_id=customer["id"] if customer else None, from_number=from_number,
                                  to_number=to_number, body=body, sid=sid)
    if customer is None:
        # Not on the client's list: we never text numbers that were not imported. Log only.
        if is_safety(body):
            messaging.alert_office(conn, client=client, campaign_id=None,
                                   subject=f"URGENT SAFETY: gas/CO text from unknown number {from_number}",
                                   line=f"URGENT {client['company_name']}: unknown number {from_number} texted about gas/CO: \"{body[:200]}\". Call them now.")
        return {"handling": "not_on_list_logged_only", "reply": None}

    campaign_id = campaign["id"] if campaign else None
    if campaign:
        conn.execute("""UPDATE campaign_customers SET first_reply_at=COALESCE(first_reply_at, ?),
                        state=CASE WHEN state='texted' THEN 'engaged' ELSE state END
                        WHERE campaign_id=? AND customer_id=?""", (clock.iso(clock.now()), campaign_id, customer["id"]))

    # 3. SAFETY - before anything else.
    if is_safety(body):
        return _safety(conn, client, customer, campaign_id, body, in_id)

    # 4. STOP - immediate, permanent, global.
    if is_stop(body):
        conn.execute("""INSERT INTO opt_outs (phone, opted_out_at, client_id, message_id, body) VALUES (?,?,?,?,?)
                        ON CONFLICT (phone) DO NOTHING""",
                     (from_number, clock.iso(clock.now()), client["id"], in_id, body[:500]))
        if campaign_id:
            _set_state(conn, campaign_id, customer["id"], "opted_out")
            appt = _active_appt(conn, campaign_id, customer["id"])
            if appt:  # we can no longer text them, so the office needs to know about the booked visit
                messaging.alert_office(
                    conn, client=client, campaign_id=campaign_id,
                    subject=f"Booked customer opted out: {_name(customer)}",
                    line=f"{client['company_name']}: {_name(customer)} {customer['phone']} replied STOP but is booked "
                         f"for {clock.slot_label(clock.parse(appt['start_at']), clock.parse(appt['end_at']))}. "
                         f"No more texts will go to them; call to confirm the visit.")
        return {"handling": "opted_out", "reply": None,
                "note": "Opt-out recorded permanently. Twilio sends the carrier-required STOP confirmation."}

    if campaign is None:
        return {"handling": "no_campaign_logged_only", "reply": None}
    state = conn.execute("SELECT state FROM campaign_customers WHERE campaign_id=? AND customer_id=?",
                         (campaign_id, customer["id"])).fetchone()["state"]
    if state in ("escalated", "safety", "opted_out"):
        return {"handling": f"thread_closed_{state}", "reply": None}
    if campaign["status"] != "active":
        return {"handling": f"held_campaign_{campaign['status']}", "reply": None}

    appt = _active_appt(conn, campaign_id, customer["id"])
    awaiting = appt is not None and appt["status"] == "awaiting_confirmation"
    context = ("We asked whether the technician made it out for the visit and whether they were home."
               if awaiting else "We texted this past customer about a booking offer.")

    # 6. Router.
    routed = llm.route(body, context)
    category = routed.get("category", "escalate")
    if category == "safety":
        return _safety(conn, client, customer, campaign_id, body, in_id)
    if awaiting and category in ("visit_kept", "visit_not_kept", "visit_unclear"):
        return _visit_confirmation(conn, client, customer, campaign_id, appt, category, body, in_id)
    if category != "booking":
        return _escalate(conn, client, customer, campaign_id, body, in_id, routed.get("escalation_type", "other"), context)

    # 7. Agent.
    slots = open_slots(conn, client["id"])
    user_block = _agent_input(conn, client, customer, campaign_id, appt, slots, body)
    result = llm.agent_turn(client, user_block)
    return _execute(conn, client, customer, campaign_id, appt, slots, result, body, in_id)


def _agent_input(conn, client, customer, campaign_id, appt, slots, body) -> str:
    history = conn.execute(
        """SELECT direction, body FROM messages WHERE campaign_id=? AND customer_id=? AND kind <> 'office_alert'
           ORDER BY id""", (campaign_id, customer["id"])).fetchall()
    transcript = "\n".join(f"{'CUSTOMER' if m['direction'] == 'in' else client['company_name'].upper()}: {m['body']}"
                           for m in history[:-1][-30:])
    slot_lines = "\n".join(f"slot_id={s['id']}: {slot_text(s)}" for s in slots[:12]) or "(no open slots)"
    booking = "none"
    if appt:
        booking = (f"{clock.slot_label(clock.parse(appt['start_at']), clock.parse(appt['end_at']))} at {appt['address']}"
                   f" (address {'confirmed' if appt['address_confirmed'] else 'not yet confirmed'})")
    now = clock.now()
    return f"""NOW: {now.strftime('%A %B %d, %Y %I:%M %p')} Eastern
CUSTOMER: {customer['first_name']} {customer['last_name']}
ADDRESS ON FILE: {customer['address'] or '(none)'}
CURRENT BOOKING: {booking}
OPEN SLOTS:
{slot_lines}

CONVERSATION SO FAR:
{transcript}

CUSTOMER'S NEW MESSAGE: {body}"""


def _reply(conn, client, customer, campaign_id, kind, text) -> str:
    messaging.send_customer_sms(conn, client=client, customer_id=customer["id"], campaign_id=campaign_id,
                                kind=kind, body=text, require_window=False)
    return text


def _safety(conn, client, customer, campaign_id, body, in_id) -> dict:
    text = (f"{client['company_name']}: If you smell gas or a carbon monoxide alarm is going off, leave the home "
            f"now and call 911 or your gas company from outside. Don't use light switches or phones inside. "
            f"We have alerted our office.")
    try:
        _reply(conn, client, customer, campaign_id, "safety", text)
    except Exception:
        log.exception("Safety reply failed")
    line = (f"URGENT SAFETY {client['company_name']}: {_name(customer)} {customer['phone']} "
            f"({customer['address']}) reported gas smell / CO alarm: \"{body[:200]}\". Told to leave and call 911/gas co.")
    messaging.alert_office(conn, client=client, campaign_id=campaign_id,
                           subject=f"URGENT SAFETY: {_name(customer)} reported gas or CO", line=line)
    _record_escalation(conn, client, customer, campaign_id, "safety", line, in_id)
    if campaign_id:
        _set_state(conn, campaign_id, customer["id"], "safety")
    return {"handling": "safety", "reply": text, "office_alert": line}


def _escalate(conn, client, customer, campaign_id, body, in_id, category, context) -> dict:
    first = customer["first_name"] or "there"
    text = f"Thanks, {first}. Someone from the {client['company_name']} office will call you shortly."
    try:
        _reply(conn, client, customer, campaign_id, "escalation", text)
    except Exception:
        log.exception("Escalation reply failed")
    summary = llm.summarize(body, context, category)
    line = f"{client['company_name']}: call {_name(customer)} {customer['phone']} - {summary}"
    messaging.alert_office(conn, client=client, campaign_id=campaign_id,
                           subject=f"Call back: {_name(customer)} ({category})", line=line)
    _record_escalation(conn, client, customer, campaign_id, category, summary, in_id)
    if campaign_id:
        _set_state(conn, campaign_id, customer["id"], "escalated")
    return {"handling": f"escalated_{category}", "reply": text, "office_alert": line}


def _record_escalation(conn, client, customer, campaign_id, category, summary, in_id):
    conn.execute("""INSERT INTO escalations (client_id, campaign_id, customer_id, category, summary, inbound_message_id,
                    routed_email, routed_sms, created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                 (client["id"], campaign_id, customer["id"], category, summary, in_id, client["office_email"],
                  client["office_sms"], clock.iso(clock.now())))


def _visit_confirmation(conn, client, customer, campaign_id, appt, category, body, in_id) -> dict:
    now = clock.iso(clock.now())
    if category == "visit_kept":
        conn.execute("""UPDATE appointments SET status='kept', resolved_at=?, resolution_source='customer_confirmed'
                        WHERE id=?""", (now, appt["id"]))
        return {"handling": "visit_kept", "reply": None}
    # Nobody came, or anything unclear: never bills, and the office hears about it.
    conn.execute("""UPDATE appointments SET status='not_kept', resolved_at=?, resolution_source=? WHERE id=?""",
                 (now, "customer_no_show" if category == "visit_not_kept" else "customer_unclear", appt["id"]))
    result = _escalate(conn, client, customer, campaign_id, body, in_id,
                       "missed_visit" if category == "visit_not_kept" else "visit_unclear",
                       "Post-visit check: customer says the technician did not make it or the visit did not happen.")
    result["handling"] = "visit_not_kept_" + result["handling"]
    return result


def _book(conn, client, customer, campaign_id, appt, slot_id, address) -> tuple[bool, str]:
    slot = conn.execute("SELECT * FROM slots WHERE id=? AND client_id=?", (slot_id, client["id"])).fetchone()
    if slot is None or clock.parse(slot["start_at"]) <= clock.now():
        return False, "That time isn't available."
    conn.execute("BEGIN IMMEDIATE")
    try:
        took = conn.execute("UPDATE slots SET status='taken' WHERE id=? AND status='open'", (slot_id,)).rowcount
        if not took:
            conn.execute("ROLLBACK")
            return False, "That time was just taken."
        addr = address or (appt["address"] if appt else customer["address"])
        if appt:
            conn.execute("UPDATE slots SET status='open' WHERE id=?", (appt["slot_id"],))
            conn.execute("""UPDATE appointments SET slot_id=?, address=?, reschedule_count=reschedule_count+1,
                            reminder_sent_at=NULL, address_confirmed=CASE WHEN ?<>'' THEN 1 ELSE address_confirmed END
                            WHERE id=?""", (slot_id, addr, address, appt["id"]))
        else:
            conn.execute("""INSERT INTO appointments (client_id, campaign_id, customer_id, slot_id, address,
                            address_confirmed, booked_at) VALUES (?,?,?,?,?,?,?)""",
                         (client["id"], campaign_id, customer["id"], slot_id, addr, int(bool(address)),
                          clock.iso(clock.now())))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    _set_state(conn, campaign_id, customer["id"], "booked")
    return True, slot_text(slot)


def _execute(conn, client, customer, campaign_id, appt, slots, result, body, in_id) -> dict:
    action = result.get("action", "escalate")
    reply = (result.get("reply") or "").strip()
    address = (result.get("address") or "").strip()
    if action == "escalate" or (action == "none" and not reply):
        return _escalate(conn, client, customer, campaign_id, body, in_id, "other",
                         f"Agent escalated: {result.get('escalation_reason') or 'outside booking scope'}")
    if action in ("book", "reschedule"):
        ok, info = _book(conn, client, customer, campaign_id, appt, int(result.get("slot_id") or 0), address)
        if not ok:
            options = "; ".join(slot_text(s) for s in open_slots(conn, client["id"])[:3])
            text = f"{info} Open times: {options}. Which works?" if options else f"{info} The office will reach out with times."
            return {"handling": "slot_unavailable", "reply": _reply(conn, client, customer, campaign_id, "reply", text)}
        new = _active_appt(conn, campaign_id, customer["id"])
        verb = "moved to" if appt else "booked for"
        text = f"{client['company_name']}: you're {verb} {info} at {new['address'] or 'your address on file'}."
        if not new["address_confirmed"]:
            text += " Is that the right address? Reply YES or send the correct one."
        text += " We'll text a reminder the day before."
        return {"handling": "rescheduled" if appt else "booked", "slot": info,
                "reply": _reply(conn, client, customer, campaign_id, "confirmation", text)}
    if action == "cancel" and appt:
        conn.execute("UPDATE appointments SET status='cancelled', resolved_at=? WHERE id=?",
                     (clock.iso(clock.now()), appt["id"]))
        conn.execute("UPDATE slots SET status='open' WHERE id=?", (appt["slot_id"],))
        _set_state(conn, campaign_id, customer["id"], "declined")
    elif action == "confirm_address" and appt:
        conn.execute("UPDATE appointments SET address_confirmed=1, address=CASE WHEN ?<>'' THEN ? ELSE address END WHERE id=?",
                     (address, address, appt["id"]))
    elif action == "decline":
        _set_state(conn, campaign_id, customer["id"], "declined")
    elif action == "maybe_later":
        _set_state(conn, campaign_id, customer["id"], "later")
    if not reply:
        return {"handling": action, "reply": None}
    return {"handling": action, "reply": _reply(conn, client, customer, campaign_id, "reply", reply)}
