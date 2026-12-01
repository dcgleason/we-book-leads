"""Command-line admin. Run `python -m wbl --help`.

There is deliberately no command that texts a phone number directly. Numbers enter only through
`customers import`, and texts go out only through campaigns and replies to those customers.
"""
import argparse
import json
import logging
import os
import shutil
import sys

from wbl import config


def _conn():
    from wbl import db

    conn = db.connect()
    db.init(conn)
    return conn


def _print_rows(rows, cols):
    if not rows:
        print("(none)")
        return
    widths = {c: max(len(c), *(len(str(r[c])) for r in rows)) for c in cols}
    print("  ".join(c.ljust(widths[c]) for c in cols))
    for r in rows:
        print("  ".join(str(r[c]).ljust(widths[c]) for c in cols))


def cmd_init(args):
    env_path = config.ROOT / ".env"
    if not env_path.exists():
        shutil.copy(config.ROOT / ".env.example", env_path)
        print(f"Created {env_path} (DRY_RUN=true). Fill in credentials when ready.")
    _conn()
    print(f"Database ready at {config.db_path()}")
    print(f"DRY_RUN={'true' if config.dry_run_global() else 'false'}  LLM_MODE={config.llm_mode()}  "
          f"LOOKUP_MODE={config.lookup_mode()}")


def cmd_seed(args):
    from wbl import clients, importer

    conn = _conn()
    cid = clients.onboard_from_file(conn, config.ROOT / "seed" / "test-heating-air.toml")
    stats = importer.import_csv(conn, cid, config.ROOT / "seed" / "test-heating-air-customers.csv")
    print(f"Seeded client test-heating-air (id {cid}); customers: {stats}")


def cmd_client(args):
    from wbl import clients

    conn = _conn()
    if args.action == "onboard":
        cid = clients.onboard_from_file(conn, args.file)
        print(f"Client saved (id {cid}).")
    elif args.action == "list":
        _print_rows(conn.execute("SELECT id, slug, company_name, twilio_number, office_email, office_sms, "
                                 "a2p_campaign_id FROM clients ORDER BY id").fetchall(),
                    ["id", "slug", "company_name", "twilio_number", "office_email", "office_sms", "a2p_campaign_id"])
    elif args.action == "show":
        row = clients.get_client(conn, args.client)
        for k in row.keys():
            print(f"{k:24} {row[k]}")
    elif args.action == "set":
        row = clients.get_client(conn, args.client)
        changes = dict(kv.split("=", 1) for kv in args.pairs)
        clients.update_client(conn, row["id"], changes)
        print("Updated: " + ", ".join(changes))


def cmd_slots(args):
    from wbl import clients

    conn = _conn()
    client = clients.get_client(conn, args.client)
    if args.action == "add":
        sid = clients.add_slot(conn, client["id"], args.start, args.end)
        print(f"Slot added (id {sid})." if sid else "Slot already exists.")
    elif args.action == "remove":
        clients.remove_slot(conn, client["id"], args.slot_id)
        print("Slot removed.")
    else:
        rows = conn.execute("SELECT id, start_at, end_at, status FROM slots WHERE client_id=? ORDER BY start_at",
                            (client["id"],)).fetchall()
        _print_rows([{**dict(r), "label": clients.slot_text(r)} for r in rows], ["id", "label", "status"])


def cmd_customers(args):
    from wbl import clients, importer

    conn = _conn()
    client = clients.get_client(conn, args.client)
    if args.action == "import":
        print(importer.import_csv(conn, client["id"], args.file))
    else:
        _print_rows(conn.execute("""SELECT c.id, first_name, last_name, phone, last_service_date, serviced_last_30_days AS recent,
                                    open_complaint AS complaint, unpaid_invoice AS unpaid,
                                    CASE WHEN o.phone IS NULL THEN '' ELSE 'STOP' END AS opt_out
                                    FROM customers c LEFT JOIN opt_outs o ON o.phone=c.phone WHERE client_id=? ORDER BY c.id""",
                                 (client["id"],)).fetchall(),
                    ["id", "first_name", "last_name", "phone", "last_service_date", "recent", "complaint", "unpaid", "opt_out"])


def cmd_campaign(args):
    from wbl import campaigns

    conn = _conn()
    a = args.action
    if a == "create":
        cid = campaigns.build(conn, args.client, args.name, args.start, size=args.size, pilot=not args.standard)
        print(f"Campaign {cid} created (dry-run on). Review with `campaign show {cid}`, "
              f"then `approval send {cid}`.")
        _show_campaign(conn, cid)
    elif a == "list":
        rows = conn.execute("""SELECT c.id, cl.slug, c.name, c.status, c.dry_run, c.is_pilot, c.planned_start
                               FROM campaigns c JOIN clients cl ON cl.id=c.client_id ORDER BY c.id""").fetchall()
        out = [{**dict(r), "approval": campaigns.approval_status(conn, campaigns.get_campaign(conn, r["id"]))} for r in rows]
        _print_rows(out, ["id", "slug", "name", "status", "approval", "dry_run", "is_pilot", "planned_start"])
    elif a == "show":
        _show_campaign(conn, args.campaign)
    elif a == "launch":
        campaigns.launch(conn, args.campaign)
        print(f"Campaign {args.campaign} is active. Texts go out on the next `tick` inside the send window.")
    elif a == "pause":
        campaigns.set_paused(conn, args.campaign, True)
        print("Paused. No automated texts go out (gas/CO safety replies still do).")
    elif a == "resume":
        campaigns.set_paused(conn, args.campaign, False)
        print("Resumed.")
    elif a == "go-live":
        campaigns.go_live(conn, args.campaign)
        print("Campaign dry-run is off. Real texts go out only if DRY_RUN=false in .env as well.")
    elif a == "close":
        conn.execute("UPDATE campaigns SET status='closed' WHERE id=?", (args.campaign,))
        print("Closed.")


def _show_campaign(conn, cid):
    from wbl import campaigns

    c = campaigns.get_campaign(conn, cid)
    print(f"Campaign {c['id']} '{c['name']}' status={c['status']} approval={campaigns.approval_status(conn, c)} "
          f"dry_run={c['dry_run']} pilot={c['is_pilot']} planned_start={c['planned_start']}")
    rows = conn.execute("""SELECT cu.id, cu.first_name, cu.last_name, cu.phone, cc.included, cc.state, cc.exclusion_reason
                           FROM campaign_customers cc JOIN customers cu ON cu.id=cc.customer_id
                           WHERE cc.campaign_id=? ORDER BY cu.id""", (cid,)).fetchall()
    _print_rows(rows, ["id", "first_name", "last_name", "phone", "included", "state", "exclusion_reason"])


def cmd_approval(args):
    from wbl import campaigns

    conn = _conn()
    if args.action == "send":
        token = campaigns.send_packet(conn, args.campaign)
        print(f"Approval packet sent to the owner (ref {token}). "
              f"{'DRY RUN: written to ' + str(config.outbox_dir()) if config.dry_run_global() else ''}")
    elif args.action == "record":
        campaigns.record_approval(conn, args.campaign, args.sender, args.text, "manual")
        print("Approval recorded.")
    elif args.action == "check-inbox":
        for line in campaigns.check_approval_inbox(conn) or ["No approval replies found (or IMAP not configured)."]:
            print(line)
    elif args.action == "show":
        c = campaigns.get_campaign(conn, args.campaign)
        print(c["packet_text"] or "No packet yet.")
        print(f"Approval: {campaigns.approval_status(conn, c)}")


def cmd_tick(args):
    from wbl import campaigns

    print(json.dumps(campaigns.tick(_conn()), indent=2, default=str))


def cmd_inbound(args):
    from wbl import agent

    if not config.dry_run_global():
        sys.exit("`inbound simulate` only runs with DRY_RUN=true, so a test can never text a real customer.")
    from wbl.phone import normalize_us

    print(json.dumps(agent.handle_inbound(_conn(), normalize_us(args.to), normalize_us(args.sender), args.body),
                     indent=2))


def cmd_appt(args):
    from wbl import campaigns, clients

    conn = _conn()
    if args.action == "no-show":
        print(campaigns.owner_no_show(conn, args.appointment, args.note or ""))
        return
    client = clients.get_client(conn, args.client)
    rows = conn.execute("""SELECT a.id, a.campaign_id, cu.first_name || ' ' || cu.last_name AS customer, s.start_at, s.end_at,
                           a.status, a.address, a.address_confirmed AS addr_ok, a.booked_at
                           FROM appointments a JOIN customers cu ON cu.id=a.customer_id JOIN slots s ON s.id=a.slot_id
                           WHERE a.client_id=? ORDER BY s.start_at""", (client["id"],)).fetchall()
    _print_rows([{**dict(r), "when": clients.slot_text(r)} for r in rows],
                ["id", "campaign_id", "customer", "when", "status", "addr_ok", "address"])


def cmd_scorecard(args):
    from wbl import scorecard

    txt, html_path, _ = scorecard.generate(_conn(), args.campaign)
    print(txt.read_text())
    print(f"Wrote {txt}\nWrote {html_path}")


def cmd_escalations(args):
    from wbl import clock

    conn = _conn()
    if args.action == "resolve":
        conn.execute("UPDATE escalations SET resolved_at=? WHERE id=?", (clock.iso(clock.now()), args.id))
        print("Resolved.")
        return
    _print_rows(conn.execute("""SELECT e.id, e.campaign_id, cu.first_name || ' ' || cu.last_name AS customer, e.category,
                                e.summary, e.routed_sms, COALESCE(e.resolved_at, 'open') AS resolved
                                FROM escalations e LEFT JOIN customers cu ON cu.id=e.customer_id ORDER BY e.id""").fetchall(),
                ["id", "campaign_id", "customer", "category", "resolved", "routed_sms", "summary"])


def cmd_messages(args):
    conn = _conn()
    sql = """SELECT id, created_at, direction, kind, from_number, to_number, status, body FROM messages
             WHERE campaign_id=?""" + (" AND customer_id=?" if args.customer else "") + " ORDER BY id"
    params = (args.campaign, args.customer) if args.customer else (args.campaign,)
    for r in conn.execute(sql, params):
        arrow = "<-" if r["direction"] == "in" else "->"
        print(f"{r['created_at']} {arrow} [{r['kind']}/{r['status']}] {r['from_number']} > {r['to_number']}: {r['body']}")


def cmd_serve(args):
    from wbl import web

    web.serve(args.host, args.port, scheduler=not args.no_scheduler)


def cmd_dashboard(args):
    import getpass

    from werkzeug.security import generate_password_hash

    pw = getpass.getpass("New dashboard password: ")
    if len(pw) < 12:
        sys.exit("Use at least 12 characters.")
    print("Add this line to .env:")
    print(f"DASHBOARD_PASSWORD_HASH={generate_password_hash(pw)}")


def build_parser():
    p = argparse.ArgumentParser(prog="wbl", description="We Book Leads admin")
    p.add_argument("--now", help="Simulated current time, Eastern (e.g. 2026-12-08T10:30). Same as WBL_NOW.")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Create .env (dry-run) and the database").set_defaults(fn=cmd_init)
    sub.add_parser("seed", help="Load the Test Heating & Air demo client").set_defaults(fn=cmd_seed)

    c = sub.add_parser("client", help="Onboard and edit clients")
    cs = c.add_subparsers(dest="action", required=True)
    x = cs.add_parser("onboard"); x.add_argument("file")
    cs.add_parser("list")
    x = cs.add_parser("show"); x.add_argument("client")
    x = cs.add_parser("set", help="e.g. client set acme a2p_campaign_id=CMxxxx office_sms=+17035550100")
    x.add_argument("client"); x.add_argument("pairs", nargs="+")
    c.set_defaults(fn=cmd_client)

    s = sub.add_parser("slots", help="Open appointment slots")
    ss = s.add_subparsers(dest="action", required=True)
    x = ss.add_parser("list"); x.add_argument("client")
    x = ss.add_parser("add"); x.add_argument("client"); x.add_argument("--start", required=True); x.add_argument("--end", required=True)
    x = ss.add_parser("remove"); x.add_argument("client"); x.add_argument("slot_id", type=int)
    s.set_defaults(fn=cmd_slots)

    cu = sub.add_parser("customers", help="Import the client's customer list")
    cus = cu.add_subparsers(dest="action", required=True)
    x = cus.add_parser("import"); x.add_argument("client"); x.add_argument("file")
    x = cus.add_parser("list"); x.add_argument("client")
    cu.set_defaults(fn=cmd_customers)

    cp = sub.add_parser("campaign", help="Create, launch, pause campaigns")
    cps = cp.add_subparsers(dest="action", required=True)
    x = cps.add_parser("create"); x.add_argument("client"); x.add_argument("--name", required=True)
    x.add_argument("--start", required=True, help="Planned first send, Eastern, e.g. 2026-12-08T10:00")
    x.add_argument("--size", type=int, default=config.PILOT_SIZE)
    x.add_argument("--standard", action="store_true", help="Paid campaign instead of the free pilot")
    cps.add_parser("list")
    for name in ("show", "launch", "pause", "resume", "go-live", "close"):
        x = cps.add_parser(name); x.add_argument("campaign", type=int)
    cp.set_defaults(fn=cmd_campaign)

    ap = sub.add_parser("approval", help="Owner approval gate")
    aps = ap.add_subparsers(dest="action", required=True)
    x = aps.add_parser("send"); x.add_argument("campaign", type=int)
    x = aps.add_parser("show"); x.add_argument("campaign", type=int)
    x = aps.add_parser("record", help="Record the owner's emailed reply by hand")
    x.add_argument("campaign", type=int); x.add_argument("--from", dest="sender", required=True)
    x.add_argument("--text", required=True)
    aps.add_parser("check-inbox")
    ap.set_defaults(fn=cmd_approval)

    sub.add_parser("tick", help="Run due sends, follow-ups, reminders, post-visit checks, scorecards").set_defaults(fn=cmd_tick)

    ib = sub.add_parser("inbound", help="Simulate an inbound text (DRY_RUN only)")
    ibs = ib.add_subparsers(dest="action", required=True)
    x = ibs.add_parser("simulate"); x.add_argument("--to", required=True, help="client Twilio number")
    x.add_argument("--from", dest="sender", required=True); x.add_argument("--body", required=True)
    ib.set_defaults(fn=cmd_inbound)

    at = sub.add_parser("appt", help="Appointments")
    ats = at.add_subparsers(dest="action", required=True)
    x = ats.add_parser("list"); x.add_argument("client")
    x = ats.add_parser("no-show", help="Owner reports a no-show (never bills)")
    x.add_argument("appointment", type=int); x.add_argument("--note")
    at.set_defaults(fn=cmd_appt)

    x = sub.add_parser("scorecard", help="Generate the scorecard now"); x.add_argument("campaign", type=int)
    x.set_defaults(fn=cmd_scorecard)

    es = sub.add_parser("escalations")
    ess = es.add_subparsers(dest="action", required=True)
    ess.add_parser("list")
    x = ess.add_parser("resolve"); x.add_argument("id", type=int)
    es.set_defaults(fn=cmd_escalations)

    x = sub.add_parser("messages", help="Message log for a campaign")
    x.add_argument("campaign", type=int); x.add_argument("--customer", type=int)
    x.set_defaults(fn=cmd_messages)

    x = sub.add_parser("serve", help="Twilio webhook + operator dashboard + scheduler")
    x.add_argument("--host", default=config.env("HOST", "127.0.0.1"))
    x.add_argument("--port", type=int, default=int(config.env("PORT", "8000")))
    x.add_argument("--no-scheduler", action="store_true")
    x.set_defaults(fn=cmd_serve)

    d = sub.add_parser("dashboard", help="Dashboard login")
    ds = d.add_subparsers(dest="action", required=True)
    ds.add_parser("set-password")
    d.set_defaults(fn=cmd_dashboard)
    return p


def main(argv=None) -> int:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)
    if args.now:
        os.environ["WBL_NOW"] = args.now
    from wbl.campaigns import CampaignError
    from wbl.clients import ConfigError

    try:
        args.fn(args)
    except (CampaignError, ConfigError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0
