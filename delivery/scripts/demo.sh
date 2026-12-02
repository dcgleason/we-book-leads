#!/usr/bin/env bash
# End-to-end dry run of a full pilot on a simulated clock, using only CLI commands.
# Uses its own database under demo-data/ so it never touches your real data. Nothing is sent.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}
export DRY_RUN=true LOOKUP_MODE=format
export WBL_DB=demo-data/demo.sqlite3 WBL_OUTBOX=demo-data/outbox WBL_REPORTS=demo-data/reports
export LOG_LEVEL=WARNING
rm -rf demo-data
T=+17035550199
wbl() { echo; echo "\$ wbl $*"; $PY -m wbl "$@"; }

echo "=== Tue Dec 1: onboard, import list, build the campaign"
wbl --now 2026-12-01T12:00 client onboard seed/test-heating-air.toml
wbl --now 2026-12-01T12:00 customers import test-heating-air seed/test-heating-air-customers.csv
wbl --now 2026-12-01T12:00 campaign create test-heating-air --name "Winter pilot" --start 2026-12-07T10:00

echo; echo "=== Launch is refused before the owner approves"
wbl --now 2026-12-01T12:00 campaign launch 1 || true

echo; echo "=== Send the approval packet (written to demo-data/outbox) and record the owner's reply"
wbl --now 2026-12-01T12:05 approval send 1
wbl --now 2026-12-02T09:00 approval record 1 --from owner@testheatingair.example --text "Approved"
wbl --now 2026-12-02T09:01 campaign launch 1

echo; echo "=== Sun Dec 6: nothing sends on Sunday"
wbl --now 2026-12-06T12:00 tick

echo; echo "=== Mon Dec 7 10:05: first texts go out"
wbl --now 2026-12-07T10:05 tick

echo; echo "=== Replies come in"
wbl --now 2026-12-07T11:00 inbound simulate --to $T --from 7035550101 --body "Yes please"
wbl --now 2026-12-07T11:02 inbound simulate --to $T --from 7035550101 --body "Thursday morning works"
wbl --now 2026-12-07T11:03 inbound simulate --to $T --from 7035550101 --body "Yes that's the right address"
wbl --now 2026-12-07T13:00 inbound simulate --to $T --from 7035550102 --body "Sure, Friday"
wbl --now 2026-12-07T15:00 inbound simulate --to $T --from 7035550103 --body "Still waiting on a refund for my last bill"
wbl --now 2026-12-07T16:00 inbound simulate --to $T --from 7035550104 --body "Our carbon monoxide alarm keeps beeping"
wbl --now 2026-12-08T10:15 inbound simulate --to $T --from 7035550102 --body "Can we move it to Saturday instead?"

echo; echo "=== Thu Dec 10 10:30: follow-up only to Erin (never replied); Alice's reminder went out yesterday"
wbl --now 2026-12-09T10:00 tick
wbl --now 2026-12-10T10:30 tick

echo; echo "=== Thu Dec 10 11:30: Alice's visit is over, ask if the tech made it"
wbl --now 2026-12-10T11:30 tick
wbl --now 2026-12-10T12:00 inbound simulate --to $T --from 7035550101 --body "Yes, he came and fixed it up"

echo; echo "=== Erin opts out after the follow-up"
wbl --now 2026-12-10T12:30 inbound simulate --to $T --from 7035550105 --body "STOP"

echo; echo "=== Fri/Sat: Brian's reminder and post-visit check; owner reports Brian as a no-show"
wbl --now 2026-12-11T10:00 tick
wbl --now 2026-12-12T12:00 tick
wbl --now 2026-12-12T13:00 appt no-show 2 --note "tech arrived, nobody home"

echo; echo "=== Mon Dec 21: day 14, the scorecard generates itself"
wbl --now 2026-12-21T10:10 tick
wbl appt list test-heating-air
wbl escalations list
wbl --now 2026-12-21T10:10 messages 1
echo; echo "=== Scorecard"
cat demo-data/reports/*.txt
echo; echo "HTML scorecard: $(ls demo-data/reports/*.html)"
