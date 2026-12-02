"""Hard business rules. Run: python -m pytest tests -q"""
import csv
import os
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wbl import agent, campaigns, clients, db, importer, messaging, scorecard  # noqa: E402

TWILIO = "+17035550199"
OWNER = "owner@testheatingair.example"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("WBL_DB", str(tmp_path / "t.sqlite3"))
    monkeypatch.setenv("WBL_OUTBOX", str(tmp_path / "outbox"))
    monkeypatch.setenv("WBL_REPORTS", str(tmp_path / "reports"))
    monkeypatch.setenv("LOOKUP_MODE", "format")
    monkeypatch.setenv("LLM_MODE", "stub")
    monkeypatch.setenv("IMAP_HOST", "")
    monkeypatch.setenv("OPERATOR_EMAIL", "")
    monkeypatch.setenv("WBL_NOW", "2026-12-01T12:00")
    c = db.connect()
    db.init(c)

    return c


def at(when):
    os.environ["WBL_NOW"] = when


def seed(conn, csv_path=None):
    cid = clients.onboard_from_file(conn, ROOT / "seed" / "test-heating-air.toml")
    importer.import_csv(conn, cid, csv_path or ROOT / "seed" / "test-heating-air-customers.csv")
    return cid


def approved_campaign(conn, start="2026-12-07T10:00", **kw):
    camp = campaigns.build(conn, "test-heating-air", "Pilot", start, **kw)
    campaigns.send_packet(conn, camp)
    campaigns.record_approval(conn, camp, OWNER, "Approved", "manual")
    campaigns.launch(conn, camp)
    return camp


def write_csv(path, rows):
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["first_name", "last_name", "phone", "address", "last_service_date",
                                           "serviced_last_30_days", "open_complaint", "unpaid_invoice"])
        w.writeheader()
        for r in rows:
            w.writerow({"first_name": "X", "last_name": "Y", "address": "1 Main St", "last_service_date": "2025-01-01",
                        "serviced_last_30_days": "no", "open_complaint": "no", "unpaid_invoice": "no", **r})
    return path


def count(conn, sql, *a):
    return conn.execute(sql, a).fetchone()[0]


# ------------------------------------------------------------------------------------- approval gate

def test_database_refuses_campaign_text_without_approval(conn):
    seed(conn)
    camp = campaigns.build(conn, "test-heating-air", "Pilot", "2026-12-07T10:00")
    conn.execute("UPDATE campaigns SET status='active' WHERE id=?", (camp,))  # even if someone forces it active
    with pytest.raises(sqlite3.IntegrityError, match="APPROVAL_GATE"):
        conn.execute("""INSERT INTO messages (client_id, campaign_id, customer_id, direction, kind, from_number, to_number,
                        body, status, et_date, created_at, updated_at)
                        VALUES (1, ?, 1, 'out', 'initial', ?, '+17035550101', 'x', 'queued', '2026-12-07', 'now', 'now')""",
                     (camp, TWILIO))


def test_launch_needs_owner_reply_of_approved(conn):
    seed(conn)
    camp = campaigns.build(conn, "test-heating-air", "Pilot", "2026-12-07T10:00")
    with pytest.raises(campaigns.CampaignError):
        campaigns.launch(conn, camp)  # no packet yet
    campaigns.send_packet(conn, camp)
    with pytest.raises(campaigns.CampaignError, match="owner email"):
        campaigns.record_approval(conn, camp, "someone@else.com", "Approved", "manual")
    with pytest.raises(campaigns.CampaignError, match="not an approval"):
        campaigns.record_approval(conn, camp, OWNER, "Approved, but change the price to $59", "manual")
    with pytest.raises(campaigns.CampaignError):
        campaigns.launch(conn, camp)
    campaigns.record_approval(conn, camp, f"Terry <{OWNER}>", "approved!\n\n> quoted packet", "manual")
    campaigns.launch(conn, camp)
    assert campaigns.get_campaign(conn, camp)["status"] == "active"


def test_change_after_approval_pauses_campaign(conn, tmp_path):
    seed(conn)
    camp = approved_campaign(conn)
    toml = (ROOT / "seed" / "test-heating-air.toml").read_text().replace("$69 (normally $129)", "$59 (normally $129)")
    (tmp_path / "c.toml").write_text(toml)
    clients.onboard_from_file(conn, tmp_path / "c.toml")
    at("2026-12-07T10:05")
    out = campaigns.tick(conn)
    assert out["initial"] == 0
    assert campaigns.get_campaign(conn, camp)["status"] == "paused"
    assert campaigns.approval_status(conn, campaigns.get_campaign(conn, camp)) == "stale"


# ------------------------------------------------------------------------------------- send window

@pytest.mark.parametrize("when,expected", [
    ("2026-12-06T12:00", 0),  # Sunday
    ("2026-12-07T09:59", 0),  # before 10 AM
    ("2026-12-07T19:00", 0),  # 7 PM is closed
    ("2026-12-07T18:59", 5),
    ("2026-12-12T10:00", 5),  # Saturday is allowed
])
def test_send_window(conn, when, expected):
    seed(conn)
    approved_campaign(conn, start="2026-12-05T10:00")
    at(when)
    assert campaigns.tick(conn)["initial"] == expected


def test_planned_start_respected(conn):
    seed(conn)
    approved_campaign(conn, start="2026-12-08T10:00")
    at("2026-12-07T11:00")
    assert campaigns.tick(conn)["initial"] == 0


# ------------------------------------------------------------------------------------- daily cap

def test_daily_cap_200_per_client(conn, tmp_path):
    rows = [{"phone": f"703555{1000 + i:04d}"} for i in range(250)]
    seed(conn, write_csv(tmp_path / "big.csv", rows))
    camp = approved_campaign(conn, size=250, pilot=False)
    at("2026-12-07T10:05")
    campaigns.tick(conn)
    at("2026-12-07T15:00")
    campaigns.tick(conn)
    assert count(conn, "SELECT COUNT(*) FROM messages WHERE kind='initial' AND campaign_id=?", camp) == 200
    at("2026-12-08T10:05")
    campaigns.tick(conn)
    assert count(conn, "SELECT COUNT(*) FROM messages WHERE kind='initial' AND campaign_id=?", camp) == 250


def test_pilot_capped_at_200(conn):
    seed(conn)
    with pytest.raises(campaigns.CampaignError):
        campaigns.build(conn, "test-heating-air", "Pilot", "2026-12-07T10:00", size=201)


# ------------------------------------------------------------------------------------- hygiene

def test_list_hygiene(conn, tmp_path):
    rows = [
        {"first_name": "Ok", "phone": "7035550201"},
        {"first_name": "Complaint", "phone": "7035550202", "open_complaint": "yes"},
        {"first_name": "Unpaid", "phone": "7035550203", "unpaid_invoice": "1"},
        {"first_name": "Flagged", "phone": "7035550204", "serviced_last_30_days": "true"},
        {"first_name": "RecentDate", "phone": "7035550205", "last_service_date": "2026-11-20"},
        {"first_name": "BadPhone", "phone": "555-1234"},
        {"first_name": "Dup", "phone": "(703) 555-0201"},
    ]
    cid = clients.onboard_from_file(conn, ROOT / "seed" / "test-heating-air.toml")
    stats = importer.import_csv(conn, cid, write_csv(tmp_path / "h.csv", rows))
    assert stats["bad_phone"] == 1 and stats["duplicates_in_file"] == 1
    camp = campaigns.build(conn, cid, "Pilot", "2026-12-07T10:00")
    got = {r["first_name"]: (r["included"], r["exclusion_reason"]) for r in conn.execute(
        """SELECT cu.first_name, cc.included, cc.exclusion_reason FROM campaign_customers cc
           JOIN customers cu ON cu.id=cc.customer_id WHERE cc.campaign_id=?""", (camp,))}
    assert got["Ok"][0] == 1
    assert got["Complaint"] == (0, "open complaint")
    assert got["Unpaid"] == (0, "unpaid invoice")
    assert got["Flagged"][0] == 0 and "30 days" in got["Flagged"][1]
    assert got["RecentDate"][0] == 0 and "30 days" in got["RecentDate"][1]


def test_flag_change_after_build_skips_customer(conn):
    seed(conn)
    approved_campaign(conn)
    conn.execute("UPDATE customers SET open_complaint=1 WHERE phone='+17035550101'")
    at("2026-12-07T10:05")
    assert campaigns.tick(conn)["initial"] == 4


# ------------------------------------------------------------------------------------- contact limits

def test_followup_only_to_non_repliers_once(conn):
    seed(conn)
    camp = approved_campaign(conn)
    at("2026-12-07T10:05")
    campaigns.tick(conn)
    at("2026-12-07T12:00")
    agent.handle_inbound(conn, TWILIO, "+17035550101", "maybe later")
    at("2026-12-09T12:00")  # day 2: too early
    assert campaigns.tick(conn)["followup"] == 0
    at("2026-12-10T10:30")  # day 3
    assert campaigns.tick(conn)["followup"] == 4
    at("2026-12-11T10:30")
    assert campaigns.tick(conn)["followup"] == 0
    per_customer = conn.execute("""SELECT customer_id, COUNT(*) n FROM messages WHERE campaign_id=? AND direction='out'
                                   AND kind IN ('initial','followup') GROUP BY customer_id""", (camp,)).fetchall()
    assert max(r["n"] for r in per_customer) == 2
    client = clients.get_client(conn, "test-heating-air")
    with pytest.raises(messaging.SendBlocked, match="CONTACT_LIMIT"):
        messaging.send_customer_sms(conn, client=client, customer_id=2, campaign_id=camp, kind="followup",
                                    body="again", require_window=False)


def test_only_imported_numbers_can_be_texted(conn):
    seed(conn)
    with pytest.raises(sqlite3.IntegrityError, match="LIST_ONLY"):
        conn.execute("""INSERT INTO messages (client_id, customer_id, direction, kind, from_number, to_number, body,
                        status, et_date, created_at, updated_at)
                        VALUES (1, 1, 'out', 'reply', ?, '+12025550123', 'hi', 'queued', 'd', 'n', 'n')""", (TWILIO,))


def test_unknown_sender_gets_no_reply(conn):
    seed(conn)
    approved_campaign(conn)
    r = agent.handle_inbound(conn, TWILIO, "+12025550123", "yes book me")
    assert r["reply"] is None
    assert count(conn, "SELECT COUNT(*) FROM messages WHERE direction='out' AND to_number='+12025550123'") == 0


def test_stop_variants_and_permanence(conn):
    seed(conn)
    approved_campaign(conn)
    at("2026-12-07T10:05")
    campaigns.tick(conn)
    for phone, text in (("+17035550101", "Stop"), ("+17035550102", "please stop texting me")):
        assert agent.handle_inbound(conn, TWILIO, phone, text)["handling"] == "opted_out"
    assert agent.handle_inbound(conn, TWILIO, "+17035550101", "yes actually book me")["reply"] is None


def test_bot_question_answered_honestly(conn):
    seed(conn)
    approved_campaign(conn)
    at("2026-12-07T10:05")
    campaigns.tick(conn)
    r = agent.handle_inbound(conn, TWILIO, "+17035550101", "Is this a bot?")
    assert "AI concierge" in r["reply"]


def test_paused_campaign_does_not_reply_but_safety_does(conn):
    seed(conn)
    camp = approved_campaign(conn)
    at("2026-12-07T10:05")
    campaigns.tick(conn)
    campaigns.set_paused(conn, camp, True)
    assert agent.handle_inbound(conn, TWILIO, "+17035550101", "yes")["reply"] is None
    assert agent.handle_inbound(conn, TWILIO, "+17035550102", "our CO alarm is going off")["handling"] == "safety"


# ------------------------------------------------------------------------------------- appointments & billing

def book(conn, phone, text="yes, Thursday morning"):
    return agent.handle_inbound(conn, TWILIO, phone, text)


def test_reminder_postvisit_kept_and_scorecard(conn):
    seed(conn)
    camp = approved_campaign(conn)
    at("2026-12-07T10:05")
    campaigns.tick(conn)
    at("2026-12-07T11:00")
    assert book(conn, "+17035550101")["handling"] == "booked"   # Thu Dec 10, 8-10 AM
    assert book(conn, "+17035550102", "yes, Friday")["handling"] == "booked"  # Fri Dec 11, 10-12
    at("2026-12-09T10:00")  # day before Thursday
    assert campaigns.tick(conn)["reminder"] == 1
    at("2026-12-10T11:30")  # after Thursday visit + 1h
    out = campaigns.tick(conn)
    assert out["postvisit"] == 1 and out["reminder"] == 1  # Friday reminder today
    assert agent.handle_inbound(conn, TWILIO, "+17035550101", "Yes he came, all good")["handling"] == "visit_kept"
    at("2026-12-11T13:30")
    campaigns.tick(conn)
    r = agent.handle_inbound(conn, TWILIO, "+17035550102", "No, nobody ever showed up")
    assert r["handling"].startswith("visit_not_kept")
    m = scorecard.metrics(conn, camp)
    assert (m["booked"], m["kept"], m["no_shows_removed"]) == (2, 1, 1)
    assert m["cost_this_batch"] == 0 and m["standard_price_equivalent"] == 85
    txt, html, _ = scorecard.generate(conn, camp)
    assert "$____________" in txt.read_text() and "Same results at standard pricing" in html.read_text()


def test_owner_no_show_never_bills(conn):
    seed(conn)
    camp = approved_campaign(conn, pilot=False)
    at("2026-12-07T10:05")
    campaigns.tick(conn)
    at("2026-12-07T11:00")
    book(conn, "+17035550101")
    appt = conn.execute("SELECT id FROM appointments").fetchone()["id"]
    at("2026-12-10T11:30")
    campaigns.tick(conn)
    agent.handle_inbound(conn, TWILIO, "+17035550101", "yes he came")
    at("2026-12-11T09:00")  # within 48h the owner says it was a no-show
    campaigns.owner_no_show(conn, appt, "tech says nobody home")
    m = scorecard.metrics(conn, camp)
    assert m["kept"] == 0 and m["cost_this_batch"] == 0


def test_no_reply_to_postvisit_never_bills(conn):
    seed(conn)
    camp = approved_campaign(conn, pilot=False)
    at("2026-12-07T10:05")
    campaigns.tick(conn)
    at("2026-12-07T11:00")
    book(conn, "+17035550101")
    at("2026-12-10T11:30")
    campaigns.tick(conn)
    assert scorecard.metrics(conn, camp)["cost_this_batch"] == 0


def test_pilot_booking_after_14_days_bills(conn):
    seed(conn)
    camp = approved_campaign(conn)
    at("2026-12-07T10:05")
    campaigns.tick(conn)
    clients.add_slot(conn, 1, "2026-12-23T10:00", "2026-12-23T12:00")
    at("2026-12-22T11:00")  # 15 days after the send
    assert book(conn, "+17035550101", "yes, Wednesday")["handling"] == "booked"
    at("2026-12-23T13:30")
    campaigns.tick(conn)
    agent.handle_inbound(conn, TWILIO, "+17035550101", "yes, tech came")
    m = scorecard.metrics(conn, camp)
    assert m["kept"] == 1 and m["cost_this_batch"] == 85


def test_day14_scorecard_generated_by_tick(conn):
    seed(conn)
    camp = approved_campaign(conn)
    at("2026-12-07T10:05")
    campaigns.tick(conn)
    at("2026-12-20T12:00")
    assert campaigns.tick(conn)["scorecards"] == 0
    at("2026-12-21T10:06")
    assert campaigns.tick(conn)["scorecards"] == 1
    assert list((Path(os.environ["WBL_REPORTS"])).glob(f"scorecard-*campaign{camp}*.html"))


# ------------------------------------------------------------------------------------- dashboard & webhook

@pytest.fixture
def web(conn, monkeypatch):
    from werkzeug.security import generate_password_hash

    monkeypatch.setenv("DASHBOARD_PASSWORD_HASH", generate_password_hash("correct horse battery"))
    monkeypatch.setenv("SECRET_KEY", "test")
    from wbl.web import create_app

    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


def login(web):
    web.post("/login", data={"user": "operator", "password": "correct horse battery"})
    with web.session_transaction() as s:
        return s["csrf"]


def test_dashboard_requires_login(web):
    assert web.get("/").status_code == 302
    assert web.get("/conversations").status_code == 302
    web.post("/login", data={"user": "operator", "password": "wrong"})
    assert web.get("/").status_code == 302


def test_dashboard_pages_and_controls(conn, web):
    seed(conn)
    camp = approved_campaign(conn)
    at("2026-12-07T10:05")
    campaigns.tick(conn)
    agent.handle_inbound(conn, TWILIO, "+17035550103", "I want to complain about my bill")
    csrf = login(web)
    home = web.get("/").get_data(as_text=True)
    assert "Test Heating &amp; Air" in home and "on record" in home
    convo = web.get("/conversations").get_data(as_text=True)
    assert "Carla" in convo and "escalated" in convo
    assert "complain about my bill" in web.get(f"/conversations/{camp}/3").get_data(as_text=True)
    assert "+17035550100" in web.get("/escalations").get_data(as_text=True)
    assert "Customer list" not in web.get(f"/conversations/{camp}/3").get_data(as_text=True)
    assert web.get(f"/campaigns/{camp}/scorecard").status_code == 200
    assert web.post(f"/campaigns/{camp}/pause", data={}).status_code == 400  # CSRF required
    web.post(f"/campaigns/{camp}/pause", data={"csrf": csrf})
    assert campaigns.get_campaign(conn, camp)["status"] == "paused"
    web.post(f"/campaigns/{camp}/resume", data={"csrf": csrf})
    assert campaigns.get_campaign(conn, camp)["status"] == "active"
    web.post("/clients/1", data={"csrf": csrf, "company_name": "Test Heating & Air", "office_sms": "7035550111",
                                 "office_email": "o@x.example", "twilio_number": TWILIO, "owner_email": OWNER})
    assert clients.get_client(conn, 1)["office_sms"] == "+17035550111"
    web.post("/clients/1/slots", data={"csrf": csrf, "start": "2026-12-14T10:00", "end": "2026-12-14T12:00"})
    assert count(conn, "SELECT COUNT(*) FROM slots WHERE start_at LIKE '2026-12-14%'") == 1
    # There is no route that adds a customer or a phone number.
    writes = [r.rule for r in web.application.url_map.iter_rules() if "POST" in r.methods]
    assert not [w for w in writes if "customer" in w or "import" in w]


def test_webhook_rejects_unsigned_requests_when_live(conn, web, monkeypatch):
    seed(conn)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "secret")
    monkeypatch.setenv("DRY_RUN", "false")
    r = web.post("/twilio/sms", data={"To": TWILIO, "From": "+17035550101", "Body": "yes"})
    assert r.status_code == 403
