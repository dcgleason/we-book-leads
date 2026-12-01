"""Every outbound SMS and email goes through this module.

send_customer_sms() is the only function that texts a customer, and it takes a customer row id,
never a raw phone number. The destination is read from the imported customer row.
Each message is logged before the provider call so the database triggers in db.py run first.
"""
import logging
import smtplib
import sqlite3
from email.message import EmailMessage

from wbl import clock, config

log = logging.getLogger("wbl.messaging")


class SendBlocked(Exception):
    """A rule refused the send (approval gate, cap, opt-out, list-only, send window)."""


def campaign_dry_run(conn, campaign_id) -> bool:
    if config.dry_run_global():
        return True
    if campaign_id is None:
        return False
    row = conn.execute("SELECT dry_run FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
    return bool(row["dry_run"]) if row else True


def _twilio():
    from twilio.rest import Client

    return Client(config.env("TWILIO_ACCOUNT_SID"), config.env("TWILIO_AUTH_TOKEN"))


def _log_message(conn, *, client_id, campaign_id, customer_id, direction, kind, from_number,
                 to_number, body, status, dry_run, twilio_sid="") -> int:
    now = clock.now()
    try:
        cur = conn.execute(
            """INSERT INTO messages (client_id, campaign_id, customer_id, direction, kind, from_number,
                   to_number, body, status, dry_run, twilio_sid, et_date, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (client_id, campaign_id, customer_id, direction, kind, from_number, to_number, body,
             status, int(dry_run), twilio_sid, clock.et_date(now), clock.iso(now), clock.iso(now)),
        )
    except sqlite3.IntegrityError as exc:
        raise SendBlocked(str(exc)) from exc
    return cur.lastrowid


def log_inbound(conn, *, client_id, campaign_id, customer_id, from_number, to_number, body, sid) -> int:
    return _log_message(conn, client_id=client_id, campaign_id=campaign_id, customer_id=customer_id,
                        direction="in", kind="inbound", from_number=from_number, to_number=to_number,
                        body=body, status="received", dry_run=False, twilio_sid=sid)


def _deliver(conn, msg_id, client, to_number, body, dry_run) -> None:
    now = clock.iso(clock.now())
    if dry_run:
        conn.execute("UPDATE messages SET status='dry_run', updated_at=? WHERE id=?", (now, msg_id))
        log.info("[DRY RUN] SMS %s -> %s: %s", client["twilio_number"], to_number, body)
        return
    if not client["a2p_campaign_id"]:
        conn.execute("UPDATE messages SET status='failed', error=?, updated_at=? WHERE id=?",
                     ("No A2P 10DLC campaign ID on file for this client", now, msg_id))
        raise SendBlocked("Client has no A2P 10DLC campaign ID; register it and run `wbl client set`")
    try:
        params = {"to": to_number, "body": body}
        if client["messaging_service_sid"]:
            params["messaging_service_sid"] = client["messaging_service_sid"]
        else:
            params["from_"] = client["twilio_number"]
        callback = config.env("PUBLIC_BASE_URL")
        if callback:
            params["status_callback"] = callback.rstrip("/") + "/twilio/status"
        msg = _twilio().messages.create(**params)
        conn.execute("UPDATE messages SET status=?, twilio_sid=?, updated_at=? WHERE id=?",
                     (msg.status or "queued", msg.sid, now, msg_id))
    except Exception as exc:  # provider failure: keep the log row, mark it failed
        conn.execute("UPDATE messages SET status='failed', error=?, updated_at=? WHERE id=?",
                     (str(exc)[:500], now, msg_id))
        raise


def send_customer_sms(conn, *, client, customer_id: int, campaign_id, kind: str, body: str,
                      require_window: bool) -> int:
    """Text a customer from the imported list. Returns the message log id."""
    if kind in ("inbound", "office_alert"):
        raise ValueError("wrong kind for a customer send")
    if require_window and not clock.in_send_window(clock.now()):
        raise SendBlocked("Outside the send window (10 AM-7 PM Eastern, Mon-Sat)")
    customer = conn.execute("SELECT phone FROM customers WHERE id = ? AND client_id = ?",
                            (customer_id, client["id"])).fetchone()
    if customer is None:
        raise SendBlocked("Customer is not on this client's imported list")
    dry = campaign_dry_run(conn, campaign_id)
    msg_id = _log_message(conn, client_id=client["id"], campaign_id=campaign_id, customer_id=customer_id,
                          direction="out", kind=kind, from_number=client["twilio_number"],
                          to_number=customer["phone"], body=body, status="queued", dry_run=dry)
    _deliver(conn, msg_id, client, customer["phone"], body, dry)
    return msg_id


def alert_office(conn, *, client, campaign_id, subject: str, line: str) -> None:
    """One-line alert to the client's office by SMS and email. Destinations come from the client row."""
    dry = campaign_dry_run(conn, campaign_id)
    body = f"{line}"[:600]
    try:
        msg_id = _log_message(conn, client_id=client["id"], campaign_id=campaign_id, customer_id=None,
                              direction="out", kind="office_alert", from_number=client["twilio_number"],
                              to_number=client["office_sms"], body=body, status="queued", dry_run=dry)
        _deliver(conn, msg_id, client, client["office_sms"], body, dry)
    except Exception:
        log.exception("Office SMS alert failed for client %s", client["id"])
    send_email(conn, to_addr=client["office_email"], subject=subject, body=line,
               client_id=client["id"], campaign_id=campaign_id)


def send_email(conn, *, to_addr: str, subject: str, body: str, client_id=None, campaign_id=None) -> None:
    """SMTP when DRY_RUN=false, otherwise an .eml file in outbox/. Email follows the global flag only."""
    dry = config.dry_run_global()
    now = clock.now()
    msg = EmailMessage()
    msg["From"] = config.env("EMAIL_FROM", "We Book Leads <ops@example.com>")
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(body, cte="8bit")
    status = "dry_run"
    if dry:
        out = config.outbox_dir()
        out.mkdir(parents=True, exist_ok=True)
        stamp = now.strftime("%Y%m%d-%H%M%S")
        safe = "".join(ch if ch.isalnum() else "-" for ch in subject)[:60]
        path = out / f"{stamp}-{safe}.eml"
        n = 1
        while path.exists():
            path = out / f"{stamp}-{safe}-{n}.eml"
            n += 1
        path.write_bytes(bytes(msg))
        log.info("[DRY RUN] email to %s written to %s", to_addr, path)
    else:
        try:
            host = config.env("SMTP_HOST")
            port = int(config.env("SMTP_PORT", "587"))
            with smtplib.SMTP(host, port, timeout=30) as smtp:
                smtp.starttls()
                smtp.login(config.env("SMTP_USER"), config.env("SMTP_PASSWORD"))
                smtp.send_message(msg)
            status = "sent"
        except Exception as exc:
            status = f"failed: {exc}"[:200]
            log.exception("Email to %s failed", to_addr)
    conn.execute("""INSERT INTO emails (client_id, campaign_id, to_addr, subject, body, status, dry_run, created_at)
                    VALUES (?,?,?,?,?,?,?,?)""",
                 (client_id, campaign_id, to_addr, subject, body, status, int(dry), clock.iso(now)))
