"""One small process: Twilio webhooks, the operator dashboard, and the scheduler thread.

Server-rendered Flask pages, no frontend framework. One operator login from .env.
The dashboard can edit clients, routing numbers and slots, and pause/resume campaigns.
It cannot add customers or phone numbers: those come only from `customers import`.
"""
import hmac
import logging
import secrets
import threading
import time
from functools import wraps

from flask import Flask, abort, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from wbl import agent, campaigns, clients, clock, config, db, scorecard
from wbl.phone import normalize_us

log = logging.getLogger("wbl.web")


def create_app() -> Flask:
    app = Flask(__name__)
    app.secret_key = config.env("SECRET_KEY") or secrets.token_hex(32)
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=config.env("PUBLIC_BASE_URL").startswith("https"),
                      PERMANENT_SESSION_LIFETIME=60 * 60 * 12)

    def conn():
        c = db.connect()
        db.init(c)
        return c

    # ------------------------------------------------------------------------------------- Twilio

    def twilio_ok() -> bool:
        token = config.env("TWILIO_AUTH_TOKEN")
        if not token:
            # No token means no live Twilio; only accept unsigned webhooks in dry-run.
            return config.dry_run_global()
        from twilio.request_validator import RequestValidator

        base = config.env("PUBLIC_BASE_URL").rstrip("/")
        url = base + request.full_path.rstrip("?") if base else request.url
        return RequestValidator(token).validate(url, request.form, request.headers.get("X-Twilio-Signature", ""))

    @app.post("/twilio/sms")
    def twilio_sms():
        if not twilio_ok():
            abort(403)
        to_n = normalize_us(request.form.get("To", "")) or request.form.get("To", "")
        from_n = normalize_us(request.form.get("From", "")) or request.form.get("From", "")
        try:
            agent.handle_inbound(conn(), to_n, from_n, request.form.get("Body", ""), request.form.get("MessageSid", ""))
        except Exception:
            log.exception("Inbound handling failed")
        # Replies go out through the REST API so every send is logged and checked. Empty TwiML here.
        return '<?xml version="1.0" encoding="UTF-8"?><Response></Response>', 200, {"Content-Type": "text/xml"}

    @app.post("/twilio/status")
    def twilio_status():
        if not twilio_ok():
            abort(403)
        sid, status = request.form.get("MessageSid", ""), request.form.get("MessageStatus", "")
        if sid and status:
            conn().execute("UPDATE messages SET status=?, error=?, updated_at=? WHERE twilio_sid=?",
                           (status, request.form.get("ErrorCode", "") or "", clock.iso(clock.now()), sid))
        return "", 204

    # ------------------------------------------------------------------------------------- auth

    def login_required(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not session.get("operator"):
                return redirect(url_for("login", next=request.path))
            if request.method == "POST" and not hmac.compare_digest(
                    request.form.get("csrf", ""), session.get("csrf", "")):
                abort(400)
            return fn(*a, **kw)
        return wrapper

    @app.context_processor
    def inject():
        return {"csrf": session.get("csrf", ""), "dry_run": config.dry_run_global(), "llm_mode": config.llm_mode()}

    @app.route("/login", methods=["GET", "POST"])
    def login():
        pw_hash = config.env("DASHBOARD_PASSWORD_HASH")
        if request.method == "POST":
            ok = (pw_hash and hmac.compare_digest(request.form.get("user", ""), config.env("DASHBOARD_USER", "operator"))
                  and check_password_hash(pw_hash, request.form.get("password", "")))
            if ok:
                session.clear()
                session.permanent = True
                session["operator"] = True
                session["csrf"] = secrets.token_hex(16)
                nxt = request.args.get("next", "/")
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
            time.sleep(1.5)
            flash("Wrong username or password.")
        return render_template("login.html", configured=bool(pw_hash))

    @app.post("/logout")
    @login_required
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # ------------------------------------------------------------------------------------- pages

    @app.get("/")
    @login_required
    def home():
        c = conn()
        rows = []
        for cl in c.execute("SELECT * FROM clients ORDER BY company_name").fetchall():
            camps = []
            for cp in c.execute("SELECT * FROM campaigns WHERE client_id=? ORDER BY id DESC", (cl["id"],)).fetchall():
                camps.append({"c": cp, "m": scorecard.metrics(c, cp["id"]),
                              "approval": campaigns.approval_status(c, cp)})
            rows.append({"client": cl, "campaigns": camps})
        open_esc = c.execute("SELECT COUNT(*) FROM escalations WHERE resolved_at IS NULL").fetchone()[0]
        return render_template("home.html", rows=rows, open_esc=open_esc)

    @app.post("/campaigns/<int:cid>/<action>")
    @login_required
    def campaign_action(cid, action):
        if action not in ("pause", "resume"):
            abort(404)
        try:
            campaigns.set_paused(conn(), cid, action == "pause")
            flash(f"Campaign {cid} {'paused' if action == 'pause' else 'resumed'}.")
        except campaigns.CampaignError as exc:
            flash(str(exc))
        return redirect(url_for("home"))

    @app.get("/campaigns/<int:cid>/scorecard")
    @login_required
    def campaign_scorecard(cid):
        c = conn()
        cp = c.execute("SELECT * FROM campaigns WHERE id=?", (cid,)).fetchone() or abort(404)
        cl = c.execute("SELECT * FROM clients WHERE id=?", (cp["client_id"],)).fetchone()
        return scorecard.render_html(cl, cp, scorecard.metrics(c, cid), clock.now())

    @app.get("/conversations")
    @login_required
    def conversations():
        c = conn()
        threads = c.execute(
            """SELECT cc.campaign_id, cc.customer_id, cc.state, cu.first_name, cu.last_name, cu.phone,
                      cl.company_name, cp.status AS campaign_status,
                      (SELECT MAX(id) FROM messages m WHERE m.campaign_id=cc.campaign_id AND m.customer_id=cc.customer_id) AS last_id,
                      (SELECT created_at FROM messages m WHERE m.campaign_id=cc.campaign_id AND m.customer_id=cc.customer_id
                         ORDER BY id DESC LIMIT 1) AS last_at,
                      (SELECT body FROM messages m WHERE m.campaign_id=cc.campaign_id AND m.customer_id=cc.customer_id
                         ORDER BY id DESC LIMIT 1) AS last_body
               FROM campaign_customers cc JOIN customers cu ON cu.id=cc.customer_id
               JOIN campaigns cp ON cp.id=cc.campaign_id JOIN clients cl ON cl.id=cp.client_id
               WHERE cc.first_reply_at IS NOT NULL ORDER BY last_id DESC""").fetchall()
        return render_template("conversations.html", threads=threads)

    @app.get("/conversations/<int:campaign_id>/<int:customer_id>")
    @login_required
    def thread(campaign_id, customer_id):
        c = conn()
        cu = c.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone() or abort(404)
        msgs = c.execute("""SELECT * FROM messages WHERE campaign_id=? AND (customer_id=? OR (kind='office_alert'
                            AND id IN (SELECT m2.id FROM messages m2 WHERE m2.campaign_id=? AND m2.body LIKE ?)))
                            ORDER BY id""", (campaign_id, customer_id, campaign_id, f"%{cu['phone']}%")).fetchall()
        st = c.execute("SELECT state FROM campaign_customers WHERE campaign_id=? AND customer_id=?",
                       (campaign_id, customer_id)).fetchone()
        return render_template("thread.html", cu=cu, msgs=msgs, state=st["state"] if st else "", campaign_id=campaign_id)

    @app.get("/escalations")
    @login_required
    def escalations():
        rows = conn().execute(
            """SELECT e.*, cu.first_name, cu.last_name, cu.phone, cl.company_name FROM escalations e
               JOIN clients cl ON cl.id=e.client_id LEFT JOIN customers cu ON cu.id=e.customer_id
               ORDER BY e.resolved_at IS NOT NULL, e.id DESC""").fetchall()
        return render_template("escalations.html", rows=rows)

    @app.post("/escalations/<int:eid>/resolve")
    @login_required
    def resolve(eid):
        conn().execute("UPDATE escalations SET resolved_at=? WHERE id=?", (clock.iso(clock.now()), eid))
        return redirect(url_for("escalations"))

    @app.route("/clients/new", methods=["GET", "POST"])
    @login_required
    def client_new():
        if request.method == "POST":
            f = request.form
            try:
                cid = clients.create_client(conn(), {k: f.get(k, "") for k in clients.EDITABLE},
                                            {k: f.get(k, "") for k in clients.OFFER_FIELDS})
                flash("Client added.")
                return redirect(url_for("client_edit", cid=cid))
            except (clients.ConfigError, Exception) as exc:
                flash(f"Not saved: {exc}")
        return render_template("client_form.html", cl=None, fields=clients.EDITABLE, offer_fields=clients.OFFER_FIELDS,
                               slots=[], form=request.form)

    @app.route("/clients/<int:cid>", methods=["GET", "POST"])
    @login_required
    def client_edit(cid):
        c = conn()
        if request.method == "POST":
            try:
                clients.update_client(c, cid, {k: request.form.get(k, "") for k in clients.EDITABLE})
                flash("Saved. If a campaign is running and its approved packet changed, it pauses until re-approved.")
            except Exception as exc:
                flash(f"Not saved: {exc}")
            return redirect(url_for("client_edit", cid=cid))
        cl = c.execute("SELECT * FROM clients WHERE id=?", (cid,)).fetchone() or abort(404)
        slots = c.execute("SELECT * FROM slots WHERE client_id=? AND status <> 'removed' ORDER BY start_at",
                          (cid,)).fetchall()
        return render_template("client_form.html", cl=cl, fields=clients.EDITABLE, offer_fields=clients.OFFER_FIELDS,
                               slots=[{**dict(s), "label": clients.slot_text(s)} for s in slots], form={})

    @app.post("/clients/<int:cid>/slots")
    @login_required
    def slot_add(cid):
        try:
            clients.add_slot(conn(), cid, request.form["start"], request.form["end"])
            flash("Slot added.")
        except Exception as exc:
            flash(f"Not added: {exc}")
        return redirect(url_for("client_edit", cid=cid))

    @app.post("/clients/<int:cid>/slots/<int:sid>/remove")
    @login_required
    def slot_remove(cid, sid):
        try:
            clients.remove_slot(conn(), cid, sid)
            flash("Slot removed.")
        except Exception as exc:
            flash(str(exc))
        return redirect(url_for("client_edit", cid=cid))

    return app


def _scheduler_loop(interval: int) -> None:
    while True:
        try:
            c = db.connect()
            db.init(c)
            result = campaigns.tick(c)
            if any(result[k] for k in ("initial", "followup", "reminder", "postvisit", "scorecards")) or result["blocked"]:
                log.info("tick: %s", result)
        except Exception:
            log.exception("Scheduler tick failed")
        time.sleep(interval)


def serve(host: str, port: int, scheduler: bool = True) -> None:
    from waitress import serve as waitress_serve

    if scheduler:
        threading.Thread(target=_scheduler_loop, args=(int(config.env("TICK_SECONDS", "300")),), daemon=True).start()
    log.info("Serving on %s:%s (DRY_RUN=%s)", host, port, config.dry_run_global())
    waitress_serve(create_app(), host=host, port=port, threads=4)
