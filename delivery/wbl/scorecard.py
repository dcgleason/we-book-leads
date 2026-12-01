"""Day-14 scorecard per campaign, as plain text and HTML.

Billing rules used here:
- Only appointments with status 'kept' count. 'kept' requires the customer's post-visit reply saying the
  tech arrived and they were home. No reply, an unclear reply, or a no-show report never bills.
- Pilot campaigns: appointments booked on or before (last initial text + 14 days) are free.
  Using the LAST initial send extends the free window when a batch spans days, so it bills less.
- A kept appointment is final for billing only after the 48-hour owner no-show window has passed.
"""
import html
from datetime import timedelta

from wbl import clock, config, messaging


def metrics(conn, campaign_id: int) -> dict:
    c = conn.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
    q = lambda sql, *a: conn.execute(sql, (campaign_id, *a)).fetchone()[0]  # noqa: E731
    m = {
        "texts_sent": q("""SELECT COUNT(*) FROM messages WHERE campaign_id=? AND direction='out'
                           AND kind IN ('initial','followup') AND status <> 'failed'"""),
        "initial_sent": q("""SELECT COUNT(*) FROM messages WHERE campaign_id=? AND direction='out' AND kind='initial'
                             AND status <> 'failed'"""),
        "followups_sent": q("""SELECT COUNT(*) FROM messages WHERE campaign_id=? AND direction='out' AND kind='followup'
                               AND status <> 'failed'"""),
        "all_outbound": q("""SELECT COUNT(*) FROM messages WHERE campaign_id=? AND direction='out'
                             AND kind <> 'office_alert' AND status <> 'failed'"""),
        "replies": q("SELECT COUNT(*) FROM campaign_customers WHERE campaign_id=? AND first_reply_at IS NOT NULL"),
        "opt_outs": q("SELECT COUNT(*) FROM campaign_customers WHERE campaign_id=? AND state='opted_out'"),
        "escalations": q("SELECT COUNT(*) FROM escalations WHERE campaign_id=?"),
        "booked": q("SELECT COUNT(*) FROM appointments WHERE campaign_id=? AND status <> 'cancelled'"),
        "cancelled": q("SELECT COUNT(*) FROM appointments WHERE campaign_id=? AND status='cancelled'"),
        "kept": q("SELECT COUNT(*) FROM appointments WHERE campaign_id=? AND status='kept'"),
        "no_shows_removed": q("SELECT COUNT(*) FROM appointments WHERE campaign_id=? AND status='not_kept'"),
        "pending": q("SELECT COUNT(*) FROM appointments WHERE campaign_id=? AND status IN ('booked','awaiting_confirmation')"),
    }
    free_until = None
    if c["is_pilot"] and c["last_initial_sent_at"]:
        free_until = clock.parse(c["last_initial_sent_at"]) + timedelta(days=config.PILOT_FREE_DAYS)
    billable = 0
    for a in conn.execute("SELECT * FROM appointments WHERE campaign_id=? AND status='kept'", (campaign_id,)):
        if free_until is not None and clock.parse(a["booked_at"]) <= free_until:
            continue
        billable += 1
    m["billable_kept"] = billable
    m["cost_this_batch"] = billable * config.PRICE_PER_KEPT
    m["standard_price_equivalent"] = m["kept"] * config.PRICE_PER_KEPT
    m["free_until"] = free_until
    return m


def render_text(client, campaign, m, generated_at) -> str:
    batch = "Free pilot batch" if campaign["is_pilot"] else "Campaign"
    free = f" (bookings through {m['free_until'].strftime('%b %d, %Y')} are free)" if m["free_until"] else ""
    return f"""WE BOOK LEADS - 14-DAY SCORECARD
{client['company_name']} | Campaign #{campaign['id']}: {campaign['name']}
Generated {generated_at.strftime('%b %d, %Y %I:%M %p')} Eastern{'  [DRY RUN - nothing was actually sent]' if campaign['dry_run'] or config.dry_run_global() else ''}

Texts sent ................................ {m['texts_sent']}  ({m['initial_sent']} first texts, {m['followups_sent']} follow-ups)
Customers who replied ..................... {m['replies']}  ({m['opt_outs']} opted out, {m['escalations']} sent to your office)
Appointments booked ....................... {m['booked']}  ({m['cancelled']} cancelled, not counted)
Appointments kept ......................... {m['kept']}
No-shows removed .......................... {m['no_shows_removed']}
Visits still to happen or confirm ......... {m['pending']}

Revenue you closed from these visits ...... $____________  (please fill in)

Your cost for this {batch.lower()}{free} ... ${m['cost_this_batch']}
Same results at standard pricing .......... ${m['standard_price_equivalent']}  ({m['kept']} kept x ${config.PRICE_PER_KEPT})

A kept appointment means the customer confirmed after the visit that the tech arrived and they were home.
No-shows, cancellations, and unconfirmed visits are never billed.
"""


def render_html(client, campaign, m, generated_at) -> str:
    e = html.escape
    dry = campaign["dry_run"] or config.dry_run_global()
    free = f"<br><small>Bookings through {m['free_until'].strftime('%b %d, %Y')} are free</small>" if m["free_until"] else ""
    rows = [
        ("Texts sent", f"{m['texts_sent']}", f"{m['initial_sent']} first texts, {m['followups_sent']} follow-ups"),
        ("Customers who replied", f"{m['replies']}", f"{m['opt_outs']} opted out, {m['escalations']} sent to your office"),
        ("Appointments booked", f"{m['booked']}", f"{m['cancelled']} cancelled, not counted"),
        ("Appointments kept", f"{m['kept']}", "tech arrived and customer was home"),
        ("No-shows removed", f"{m['no_shows_removed']}", "never billed"),
        ("Visits still to happen or confirm", f"{m['pending']}", ""),
        ("Revenue you closed", "$__________", "please fill in"),
        (f"Your cost for this {'pilot batch' if campaign['is_pilot'] else 'campaign'}", f"${m['cost_this_batch']}", free),
        ("Same results at standard pricing", f"${m['standard_price_equivalent']}", f"{m['kept']} kept &times; ${config.PRICE_PER_KEPT}"),
    ]
    body = "\n".join(
        f"<tr><th>{e(a)}</th><td class='n'>{e(b)}</td><td class='d'>{c}</td></tr>" for a, b, c in rows)
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Scorecard - {e(client['company_name'])}</title>
<style>
body{{font:15px/1.45 -apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#1a1a1a;max-width:720px;margin:32px auto;padding:0 20px}}
h1{{font-size:20px;margin:0}} .sub{{color:#555;margin:4px 0 20px}}
table{{width:100%;border-collapse:collapse}} th,td{{padding:10px 8px;border-bottom:1px solid #e3e3e3;text-align:left;vertical-align:top}}
th{{font-weight:600;width:42%}} td.n{{font-size:18px;font-weight:700;white-space:nowrap}} td.d{{color:#555;font-size:13px}}
.dry{{background:#fff4d6;border:1px solid #e8c66a;padding:8px 12px;margin-bottom:16px}}
.foot{{color:#555;font-size:13px;margin-top:18px}}
@media print{{body{{margin:0}}}}
</style></head><body>
<h1>14-Day Scorecard: {e(client['company_name'])}</h1>
<div class="sub">Campaign #{campaign['id']}: {e(campaign['name'])} &middot; generated {generated_at.strftime('%b %d, %Y %I:%M %p')} Eastern</div>
{'<div class="dry">Dry run: nothing was actually sent.</div>' if dry else ''}
<table>{body}</table>
<p class="foot">A kept appointment means the customer confirmed after the visit that the tech arrived and they were home.
No-shows, cancellations, and unconfirmed visits are never billed.</p>
</body></html>"""


def generate(conn, campaign_id: int, notify: bool = False) -> tuple:
    campaign = conn.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
    client = conn.execute("SELECT * FROM clients WHERE id=?", (campaign["client_id"],)).fetchone()
    m = metrics(conn, campaign_id)
    now = clock.now()
    out = config.reports_dir()
    out.mkdir(parents=True, exist_ok=True)
    stem = f"scorecard-{client['slug']}-campaign{campaign_id}-{now.strftime('%Y%m%d')}"
    txt_path, html_path = out / f"{stem}.txt", out / f"{stem}.html"
    text = render_text(client, campaign, m, now)
    txt_path.write_text(text)
    html_path.write_text(render_html(client, campaign, m, now))
    if notify:
        conn.execute("UPDATE campaigns SET scorecard_generated_at=? WHERE id=?", (clock.iso(now), campaign_id))
        operator = config.env("OPERATOR_EMAIL")
        if operator:
            messaging.send_email(conn, to_addr=operator, subject=f"Day-14 scorecard ready: {client['company_name']}",
                                 body=f"Files:\n{txt_path}\n{html_path}\n\n{text}", client_id=client["id"],
                                 campaign_id=campaign_id)
    return txt_path, html_path, m
