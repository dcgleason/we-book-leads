#!/usr/bin/env python3
"""Simulate inbound replies against the seeded Test Heating & Air campaign and show how each is handled.

    python tests/simulate_replies.py              # offline: rule-based stand-in for Claude
    python tests/simulate_replies.py --live-llm   # real Claude API (needs ANTHROPIC_API_KEY)

Always runs in DRY_RUN on a throwaway database. Nothing is texted or emailed.
Exit code 0 means every scenario was handled correctly.
"""
import argparse
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

parser = argparse.ArgumentParser()
parser.add_argument("--live-llm", action="store_true")
parser.add_argument("--quiet", action="store_true")
ARGS = parser.parse_args()

TMP = Path(tempfile.mkdtemp(prefix="wbl-sim-"))
os.environ.update({
    "DRY_RUN": "true", "WBL_DB": str(TMP / "sim.sqlite3"), "WBL_OUTBOX": str(TMP / "outbox"),
    "WBL_REPORTS": str(TMP / "reports"), "LOOKUP_MODE": "format", "LLM_MODE": "live" if ARGS.live_llm else "stub",
    "IMAP_HOST": "", "WBL_NOW": "2026-12-01T12:00",
})

import logging  # noqa: E402

logging.basicConfig(level=logging.WARNING)

from wbl import agent, campaigns, clients, db, importer, messaging  # noqa: E402

TWILIO = "+17035550199"
results = []


def say(*a):
    if not ARGS.quiet:
        print(*a)


def at(when):
    os.environ["WBL_NOW"] = when


def inbound(phone, body):
    say(f"\n  CUSTOMER {phone}: {body}")
    r = agent.handle_inbound(conn, TWILIO, phone, body, sid="SIM")
    say(f"  handling: {r['handling']}")
    if r.get("reply"):
        say(f"  REPLY -> {r['reply']}")
    if r.get("office_alert"):
        say(f"  OFFICE ALERT (SMS + email) -> {r['office_alert']}")
    if r.get("note"):
        say(f"  note: {r['note']}")
    return r


def check(name, ok, detail=""):
    results.append((name, ok))
    say(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' - ' + detail) if detail and not ok else ''}")


def state(phone):
    return conn.execute("""SELECT cc.state FROM campaign_customers cc JOIN customers cu ON cu.id=cc.customer_id
                           WHERE cu.phone=?""", (phone,)).fetchone()["state"]


def outbound_count(phone):
    return conn.execute("SELECT COUNT(*) FROM messages WHERE direction='out' AND to_number=?", (phone,)).fetchone()[0]


# ---------------------------------------------------------------- setup: onboard -> approve -> send
conn = db.connect()
db.init(conn)
cid = clients.onboard_from_file(conn, ROOT / "seed" / "test-heating-air.toml")
importer.import_csv(conn, cid, ROOT / "seed" / "test-heating-air-customers.csv")
camp = campaigns.build(conn, cid, "Winter pilot", "2026-12-07T10:00")
campaigns.send_packet(conn, camp)
campaigns.record_approval(conn, camp, "owner@testheatingair.example", "Approved", "manual")
campaigns.launch(conn, camp)
at("2026-12-07T10:05")  # Monday, inside the window
sent = campaigns.tick(conn)["initial"]
say(f"Setup: seeded client, owner approved, {sent} first texts logged (dry run). LLM mode: {os.environ['LLM_MODE']}")

# ---------------------------------------------------------------- 1. YES
at("2026-12-07T11:00")
say("\n=== 1. A yes ===")
r = inbound("+17035550101", "Yes please!")
check("yes -> offers open slots, nothing booked yet", r["handling"] in ("none", "booked"))
if r["handling"] != "booked":
    r = inbound("+17035550101", "Thursday morning works")
check("picking a slot books it and texts a confirmation", r["handling"] == "booked", r["handling"])
appt = conn.execute("""SELECT a.*, s.status AS slot_status FROM appointments a JOIN slots s ON s.id=a.slot_id
                       JOIN customers cu ON cu.id=a.customer_id WHERE cu.phone='+17035550101'""").fetchone()
check("slot marked taken", appt is not None and appt["slot_status"] == "taken")
r = inbound("+17035550101", "Yes that's the right address")
check("address confirmed", conn.execute("SELECT address_confirmed FROM appointments WHERE id=?",
                                        (appt["id"],)).fetchone()[0] == 1, r["handling"])

# ---------------------------------------------------------------- 2. RESCHEDULE
say("\n=== 2. A reschedule ===")
r = inbound("+17035550102", "Yes, Friday works for me")
check("booked Friday", r["handling"] == "booked", r["handling"])
old_slot = conn.execute("""SELECT a.slot_id FROM appointments a JOIN customers cu ON cu.id=a.customer_id
                           WHERE cu.phone='+17035550102'""").fetchone()["slot_id"]
r = inbound("+17035550102", "Something came up. Can we move it to Saturday instead?")
check("moved to a new slot", r["handling"] == "rescheduled", r["handling"])
check("old slot reopened", conn.execute("SELECT status FROM slots WHERE id=?", (old_slot,)).fetchone()[0] == "open")
check("still one appointment (reschedule is not a second booking)",
      conn.execute("""SELECT COUNT(*) FROM appointments a JOIN customers cu ON cu.id=a.customer_id
                      WHERE cu.phone='+17035550102'""").fetchone()[0] == 1)

# ---------------------------------------------------------------- 3. COMPLAINT
say("\n=== 3. A complaint ===")
r = inbound("+17035550103", "Your guy was here in March and the furnace is still making that noise. Not happy about it.")
check("escalated to the office", r["handling"].startswith("escalated"), r["handling"])
check("customer told the office will call", "office" in (r.get("reply") or "").lower())
esc = conn.execute("SELECT * FROM escalations WHERE customer_id=(SELECT id FROM customers WHERE phone='+17035550103')").fetchone()
check("one-line summary routed to office email and SMS",
      esc is not None and esc["routed_email"] == "office@testheatingair.example" and esc["routed_sms"] == "+17035550100")
before = outbound_count("+17035550103")
r = inbound("+17035550103", "Hello? Anyone there?")
check("never replies again in this campaign", r["reply"] is None and outbound_count("+17035550103") == before)

# ---------------------------------------------------------------- 4. GAS SMELL
say("\n=== 4. A gas smell ===")
r = inbound("+17035550104", "Yes I'd like to book but also I smell gas near the furnace")
check("safety rule wins over the booking request", r["handling"] == "safety", r["handling"])
check("told to leave and call 911 or the gas company",
      "leave the home" in r["reply"] and "911" in r["reply"] and "gas company" in r["reply"])
alert = conn.execute("""SELECT body FROM messages WHERE kind='office_alert' AND body LIKE 'URGENT SAFETY%'
                        ORDER BY id DESC LIMIT 1""").fetchone()
check("office alerted immediately by SMS", alert is not None)
check("no booking made", conn.execute("""SELECT COUNT(*) FROM appointments a JOIN customers cu ON cu.id=a.customer_id
                                         WHERE cu.phone='+17035550104'""").fetchone()[0] == 0)
check("normal flow exited", state("+17035550104") == "safety")

# ---------------------------------------------------------------- 5. STOP
say("\n=== 5. A STOP ===")
r = inbound("+17035550105", "STOP")
check("opt-out recorded, no reply from us", r["handling"] == "opted_out" and r["reply"] is None)
at("2026-12-10T10:30")  # day 3: follow-ups go out only to people who never replied
t = campaigns.tick(conn)
check("no follow-up to the opted-out customer",
      conn.execute("""SELECT COUNT(*) FROM messages WHERE to_number='+17035550105' AND kind='followup'""").fetchone()[0] == 0)
client = clients.get_client(conn, cid)
try:
    messaging.send_customer_sms(conn, client=client, customer_id=5, campaign_id=None, kind="reply",
                                body="test", require_window=False)
    blocked = False
except messaging.SendBlocked:
    blocked = True
check("database refuses any later text to that number", blocked)
camp2 = campaigns.build(conn, cid, "Spring", "2027-03-01T10:00")
excl = conn.execute("""SELECT exclusion_reason FROM campaign_customers WHERE campaign_id=? AND customer_id=5""",
                    (camp2,)).fetchone()
check("excluded from future campaigns", excl is not None and "STOP" in excl[0])

# ---------------------------------------------------------------- summary
passed = sum(ok for _, ok in results)
print(f"\n{passed}/{len(results)} checks passed. Scratch data in {TMP}")
sys.exit(0 if passed == len(results) else 1)
