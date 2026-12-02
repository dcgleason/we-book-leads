# We Book Leads: pilot delivery system

This system texts a contractor's past customers, books visits into slots the owner provides, and reports the results on day 14. It is one Python process with a SQLite database. You run it through CLI commands and config files, plus a small operator dashboard. **Dry-run is on by default:** nothing goes to Twilio or SMTP until you set `DRY_RUN=false`.

**Why Python:** the stdlib already covers SQLite, time zones, SMTP/IMAP and TOML, and Anthropic and Twilio both ship first-party Python SDKs. Flask with server-rendered templates covers the webhook and the dashboard with no frontend build. The whole project is five runtime dependencies.

## Quick start (dry run, about 2 minutes)

```bash
cd delivery
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m wbl init                    # creates .env (DRY_RUN=true) and data/wbl.sqlite3
./scripts/demo.sh                     # full pilot on a simulated clock, Dec 1 -> day 14 scorecard
python tests/simulate_replies.py      # yes / reschedule / complaint / gas smell / STOP, with PASS/FAIL checks
python -m pytest tests -q             # 27 rule tests: gate, window, cap, hygiene, limits, billing, dashboard
```

Without `ANTHROPIC_API_KEY`, conversations use a rule-based stand-in (`LLM_MODE=stub`), so everything runs offline. With a key set, replies come from Claude. Run `python tests/simulate_replies.py --live-llm` to exercise the real models.

## Environment variables (`.env`)

| Variable | Purpose |
|---|---|
| `DRY_RUN` | `true` (default): log SMS, write emails to `outbox/`. `false`: really send. |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` | Sending, Lookup, and webhook signature checks |
| `PUBLIC_BASE_URL` | Public https URL of `wbl serve`, for signature checks and delivery-status callbacks |
| `ANTHROPIC_API_KEY` | Claude API |
| `AGENT_MODEL` / `AGENT_EFFORT` | Customer-facing replies. Default `claude-fable-5-2`, `medium` |
| `ROUTER_MODEL` | Intent tagging and one-line office summaries. Default `claude-haiku-5-5` |
| `LLM_MODE` | `auto` (live if a key is set), `live`, or `stub` |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_FROM` | Approval packets, office alerts, scorecards |
| `IMAP_HOST`, `IMAP_USER`, `IMAP_PASSWORD` | Reads the owner's "Approved" replies automatically. Leave `IMAP_HOST` empty to record approvals by hand. |
| `OPERATOR_EMAIL` | Day-14 scorecards are emailed here |
| `LOOKUP_MODE` | `auto` (Twilio Lookup when live, format check in dry-run), `live`, `format` |
| `LOOKUP_LINE_TYPE` | `true` also drops landlines (about $0.008 per number). Default `false`. |
| `DASHBOARD_USER`, `DASHBOARD_PASSWORD_HASH`, `SECRET_KEY` | Operator login. Hash from `python -m wbl dashboard set-password` |
| `HOST`, `PORT`, `TICK_SECONDS` | Server bind address and scheduler interval (default 300 s) |
| `WBL_NOW` | Simulated clock for demos (Eastern). Leave empty in production. |

Gmail with an app password works for both SMTP and IMAP at no cost.

## The exact commands

All commands are `python -m wbl ...`. Add `--now 2026-12-08T10:30` to any command to run it on a simulated clock.

**1. Onboard a client.** Copy `seed/test-heating-air.toml`, fill it in, then:
```bash
python -m wbl client onboard clients/acme-hvac.toml
python -m wbl client set acme-hvac a2p_brand_id=BNxxxx a2p_campaign_id=CMxxxx   # after you register 10DLC
python -m wbl slots add acme-hvac --start 2026-12-10T08:00 --end 2026-12-10T10:00
python -m wbl slots list acme-hvac
```
The first text must contain `{company}` and the line `Reply STOP to opt out.`, or onboarding refuses it.

**2. Import the customer list.** CSV columns: `first_name,last_name,phone,address,last_service_date,serviced_last_30_days,open_complaint,unpaid_invoice` (yes/no flags).
```bash
python -m wbl customers import acme-hvac acme-customers.csv
```
This is the only way a phone number enters the system.

**3. Build the campaign** (applies list hygiene and phone lookup, picks up to 200):
```bash
python -m wbl campaign create acme-hvac --name "Winter pilot" --start 2026-12-08T10:00
python -m wbl campaign show 1          # who is in, who is out and why
```

**4. Send the approval packet and record approval:**
```bash
python -m wbl approval send 1          # emails the owner: exact texts, offer, schedule, list summary
python -m wbl approval check-inbox     # picks up an "Approved" reply over IMAP (tick also does this)
# or, if you read the reply yourself:
python -m wbl approval record 1 --from owner@acme.com --text "Approved"
```

**5. Launch:**
```bash
python -m wbl campaign launch 1        # refused unless the current packet is approved
python -m wbl serve                    # webhook + dashboard + scheduler every 5 min
# or without the server: */5 * * * * cd /path/delivery && .venv/bin/python -m wbl tick
```
Point the Twilio number's "A message comes in" webhook to `https://YOUR_HOST/twilio/sms` (HTTP POST).

**6. Go live** (only after A2P 10DLC is approved):
```bash
# set DRY_RUN=false in .env, then turn off dry-run for this one campaign:
python -m wbl campaign go-live 1
```
A real text needs both switches: `DRY_RUN=false` globally and `go-live` on the campaign. Every new campaign starts in dry-run.

**7. Scorecard.** It generates itself on day 14 and is emailed to `OPERATOR_EMAIL`. To build it on demand:
```bash
python -m wbl scorecard 1              # writes reports/scorecard-*.txt and .html
```

**Day to day:**
```bash
python -m wbl campaign pause 1 / resume 1
python -m wbl escalations list / escalations resolve 3
python -m wbl appt list acme-hvac
python -m wbl appt no-show 7 --note "tech arrived, nobody home"
python -m wbl messages 1 [--customer 4]  # full TCPA log for a campaign
```

## How it works

- **Routing.** The Twilio number a text arrives on identifies the client. The sender's number identifies the customer on that client's list, and from there the campaign. Each reply continues from stored state.
- **Order of checks on every inbound text:**
  1. The gas/CO safety pattern runs first, before any model sees the text.
  2. STOP.
  3. Closed threads and paused campaigns get no reply.
  4. Haiku tags the message: booking, escalate, or post-visit answer.
  5. Fable writes the reply and picks one action: book, reschedule, cancel, confirm_address, decline, maybe_later, or escalate.
  6. Code checks the action and executes it. The model never writes to the database directly.
- **Escalations.** The customer gets "the office will call you." The office gets a one-line summary by email and SMS. The thread closes for the rest of the campaign.
- **Safety.** The customer is told to leave and call 911 or the gas company. The office gets an urgent alert. The thread closes. The safety reply still goes out when the campaign is paused or the customer has opted out.
- **Rules the database enforces** (triggers in `wbl/db.py`). These hold even if a code path has a bug:
  - No campaign text without an approval of the exact current packet.
  - Campaign texts only while the campaign is active.
  - At most one initial text and one follow-up per customer per campaign.
  - At most 200 campaign texts per client per Eastern day.
  - Texts only to numbers on that client's imported list.
  - Office alerts only to that client's stored office number.
  - No text to an opted-out number except a safety reply.
- **Logging.** Every inbound and outbound message is stored with UTC timestamps, Twilio SID, status, and dry-run flag. Each outbound row is written before the provider call.
- **Dashboard** (`/` after `wbl serve`):
  - clients and campaigns with live counts and approval status
  - conversations with the full history
  - the escalation queue with routing
  - client and slot editing, pause/resume, and the scorecard
  - It cannot add customers or numbers.

## Choices made where the spec was ambiguous

When a rule could be read two ways, I picked the reading that sends fewer texts or bills less.

1. **The 2-text limit covers campaign texts only** (initial and follow-up). Replies to a customer's own message, booking confirmations, the day-before reminder and the post-visit check are conversational and don't count. They only go to people who replied.
2. **The send window applies to everything the system starts on its own:** initial texts, follow-ups, reminders and post-visit checks. Replies to a customer's own message go out when they text, so a 9 PM question gets an answer.
3. **Follow-up** goes out from day 3. If it can't go out by day 6 (pause, Sunday, cap), it is skipped.
4. **Reminder** goes out on the last sending day before the visit, so Saturday for a Monday visit. Visits booked less than 24 hours ahead get no reminder; the confirmation covers it.
5. **STOP is global.** It blocks the number for every client, not just the one it was sent to. "Please stop texting me", "remove me", "wrong number" and similar phrases count as STOP too. A later START does not undo it here.
6. **We send no STOP confirmation.** Twilio's opt-out handling already sends the carrier-required one, and a second would be redundant.
7. **"Kept" requires the customer to answer the post-visit text** saying the tech came and they were home. No answer, an unclear answer, "nobody came", or an owner no-show report means not kept, and it never bills. Owner no-show reports are accepted even after 48 hours; the CLI notes when one is late.
8. **The pilot's free window** is 14 days from the last initial text of the batch. That is later than the first send whenever a batch spans more than one day.
9. **"Nobody came" also escalates to the office,** since it is a service failure.
10. **Pausing stops all automated texts,** including agent replies and reminders. Gas/CO safety replies still go out. Inbound texts are logged and visible in the dashboard.
11. **Any change after approval pauses the campaign.** The approval covers the texts, offer, sender number, start date and customer list. Changing any of them pauses the campaign until a new packet is approved. Hygiene flags that change after the build (a new complaint, for example) just skip that customer.
12. **Customers already in another open campaign** for the same client are excluded.
13. **Office alert texts** go only to the client's stored office number. They are the one outbound SMS that is not to an imported customer, and the spec requires them.
14. **Email follows only the global `DRY_RUN`.** This lets you send a real approval packet while the campaign itself is still in dry-run.
15. **Live sends refuse to run** when the client has no A2P 10DLC campaign ID on file.

## Running costs (estimates)

Sending, before any paying client:
- Twilio: a number is about $1.15 per month. SMS runs about $0.008–0.011 per segment plus carrier fees, so roughly $5–8 for a 200-person pilot. A2P 10DLC registration fees are separate and one-time or monthly.
- Twilio Lookup basic validation is free. Line-type checks are off by default.

Claude:
- Fable 5.2 on customer replies: my estimate is about $0.05 per reply, roughly $6 per pilot at 30 engaged customers × 4 turns. Setting `AGENT_MODEL=claude-opus-5-5` costs about half.
- Haiku routing and summaries: well under $0.01 per message.

Infrastructure: one small VPS at $4–6 per month runs `wbl serve`. Put Caddy in front for free HTTPS. SQLite needs no hosting.

## Layout

```
wbl/db.py          schema + enforcement triggers
wbl/campaigns.py   build, hygiene, packet, approval, launch, scheduler tick
wbl/agent.py       inbound handling: safety -> STOP -> router -> agent -> actions
wbl/llm.py         Claude calls (router + agent) and the offline stub
wbl/messaging.py   the only code that sends SMS/email; logs before sending
wbl/scorecard.py   day-14 scorecard (txt + html) and billing rules
wbl/web.py         Twilio webhook, dashboard, scheduler thread
wbl/cli.py         all admin commands
seed/              Test Heating & Air: 5 customers, 4 slots
scripts/demo.sh    full pilot, end to end, on a simulated clock
tests/             simulate_replies.py (the 5 reply scenarios) and test_rules.py
```
