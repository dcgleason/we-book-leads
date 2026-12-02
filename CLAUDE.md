# We Book Leads: repo instructions

This repo holds the marketing site (root HTML files) and the delivery system (`delivery/`, see `delivery/README.md`).

## The business
We Book Leads reactivates a contractor's past customers by text and books appointments on the contractor's calendar. Clients are HVAC and plumbing shops in Northern Virginia with 3–15 trucks. Pricing is $85 per kept appointment, meaning the tech arrived and the customer was home. The entry offer is a free pilot: we text 200 of the shop's past customers, and appointments booked from that group within 14 days of the send are free.

## Goals
- Land a first paying client with the free pilot, then convert pilots to paid campaigns at $85 per kept appointment.
- Grow to 10–15 clients over two years. One operator runs it in evening hours, so the system must run itself during the day.
- Day-90 check: 150 shops contacted, 15 owner conversations. Fewer than 2 paying clients means the offer gets reworked or stopped. Build for the pilot stage, not for unproven scale.
- Keep running costs under $25/month before the first paying client: Twilio pay-as-you-go, SQLite, one small server, no paid SaaS add-ons.
- The texting conversation is the product. Use the strongest Claude model for customer-facing replies and a small cheap model for routing, intent tagging and one-line summaries.
- When a cost/quality tradeoff is unclear, spend on the conversation, save everywhere else, and flag the choice to the operator.

## Architecture
- Each client has its own Twilio number. The destination number identifies the client, the sender identifies the customer and campaign, and the conversation continues from stored state.
- Escalations go to the client's office email and office SMS number, both stored per client.
- The conversation agent does booking work only: yes/no/maybe later, picking or moving a time, confirming the address, and questions the approved offer answers. Everything else escalates. The gas-smell / CO-alarm safety rule runs before all other logic.
- Twilio handles sending, receiving and STOP. A2P 10DLC brand and campaign IDs are stored per client; registration happens outside this codebase.
- Operator dashboard (in scope, simple, server-rendered, one login):
  - Shows: clients and campaigns with live counts (sent, replies, booked, kept), every live thread with its full history, the escalation queue with summary and routing, and owner-approval status.
  - Controls: add/edit clients and their routing numbers, manage slots, pause/resume campaigns, view the day-14 scorecard.

## Standing rules
- Dry-run mode stays available and stays the default for any new campaign until the operator says otherwise.
- Never add a way to text a number that did not come from a client's own imported customer list.
- Log every message in and out with timestamps.
- If a change would raise monthly running costs, say so before making it.
- Business rules in `delivery/wbl/db.py` triggers and `delivery/wbl/config.py` are hard requirements. Do not relax them to make something work.
- When a requirement is ambiguous, choose the option that sends fewer texts and bills less, and note it in `delivery/README.md`.
- Before committing changes to `delivery/`, run `cd delivery && python -m pytest tests -q && python tests/simulate_replies.py`.
