"""SQLite storage. Hard business rules that protect customers are enforced as triggers, so no code
path (CLI, dashboard, webhook, a future script) can skip them:

- No campaign text (initial or follow-up) can be logged, and therefore sent, without an approval
  record whose packet hash matches the campaign's current packet.
- At most one initial and one follow-up per customer per campaign.
- At most 200 campaign texts per client per Eastern calendar day.
- Outbound customer texts go only to the phone number stored on that client's imported customer row.
- Nothing goes to an opted-out number except a gas/CO safety reply.
- Office alerts go only to the client's stored office SMS number.

Every send is logged as a row in `messages` BEFORE the Twilio call, so the triggers run first.
"""
import sqlite3
from pathlib import Path

from wbl import config

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    company_name TEXT NOT NULL,
    trade TEXT NOT NULL DEFAULT 'HVAC',
    owner_name TEXT NOT NULL DEFAULT '',
    owner_email TEXT NOT NULL,
    office_email TEXT NOT NULL,
    office_sms TEXT NOT NULL,
    twilio_number TEXT NOT NULL UNIQUE,
    messaging_service_sid TEXT NOT NULL DEFAULT '',
    a2p_brand_id TEXT NOT NULL DEFAULT '',
    a2p_campaign_id TEXT NOT NULL DEFAULT '',
    offer_text TEXT NOT NULL,
    visit_price TEXT NOT NULL,
    visit_includes TEXT NOT NULL,
    visit_duration TEXT NOT NULL,
    first_text_template TEXT NOT NULL,
    followup_text_template TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS customers (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients(id),
    external_id TEXT NOT NULL DEFAULT '',
    first_name TEXT NOT NULL DEFAULT '',
    last_name TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL,
    address TEXT NOT NULL DEFAULT '',
    last_service_date TEXT NOT NULL DEFAULT '',
    serviced_last_30_days INTEGER NOT NULL DEFAULT 0,
    open_complaint INTEGER NOT NULL DEFAULT 0,
    unpaid_invoice INTEGER NOT NULL DEFAULT 0,
    phone_valid INTEGER,
    lookup_note TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    UNIQUE (client_id, phone)
);

CREATE TABLE IF NOT EXISTS opt_outs (
    phone TEXT PRIMARY KEY,
    opted_out_at TEXT NOT NULL,
    client_id INTEGER,
    message_id INTEGER,
    body TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS slots (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients(id),
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'taken', 'removed')),
    created_at TEXT NOT NULL,
    UNIQUE (client_id, start_at)
);

CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients(id),
    name TEXT NOT NULL,
    is_pilot INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'awaiting_approval', 'approved', 'active', 'paused', 'closed')),
    dry_run INTEGER NOT NULL DEFAULT 1,
    planned_start TEXT NOT NULL,
    packet_hash TEXT NOT NULL DEFAULT '',
    packet_text TEXT NOT NULL DEFAULT '',
    packet_sent_at TEXT,
    launched_at TEXT,
    first_send_at TEXT,
    last_initial_sent_at TEXT,
    scorecard_generated_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campaign_customers (
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    included INTEGER NOT NULL,
    exclusion_reason TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'skipped', 'texted', 'engaged', 'booked', 'declined', 'later',
                         'escalated', 'safety', 'opted_out')),
    initial_sent_at TEXT,
    followup_sent_at TEXT,
    first_reply_at TEXT,
    PRIMARY KEY (campaign_id, customer_id)
);

CREATE TABLE IF NOT EXISTS appointments (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients(id),
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    slot_id INTEGER NOT NULL REFERENCES slots(id),
    status TEXT NOT NULL DEFAULT 'booked'
        CHECK (status IN ('booked', 'cancelled', 'awaiting_confirmation', 'kept', 'not_kept')),
    address TEXT NOT NULL DEFAULT '',
    address_confirmed INTEGER NOT NULL DEFAULT 0,
    booked_at TEXT NOT NULL,
    reschedule_count INTEGER NOT NULL DEFAULT 0,
    reminder_sent_at TEXT,
    postvisit_sent_at TEXT,
    resolved_at TEXT,
    resolution_source TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
    packet_hash TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    raw_text TEXT NOT NULL,
    method TEXT NOT NULL CHECK (method IN ('imap', 'manual')),
    received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    client_id INTEGER REFERENCES clients(id),
    campaign_id INTEGER REFERENCES campaigns(id),
    customer_id INTEGER REFERENCES customers(id),
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    kind TEXT NOT NULL CHECK (kind IN ('inbound', 'initial', 'followup', 'reply', 'confirmation',
                                       'reminder', 'postvisit', 'safety', 'escalation',
                                       'office_alert')),
    from_number TEXT NOT NULL,
    to_number TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL,
    dry_run INTEGER NOT NULL DEFAULT 0,
    twilio_sid TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    et_date TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_messages_thread ON messages (campaign_id, customer_id, id);
CREATE INDEX IF NOT EXISTS ix_messages_from ON messages (from_number);

CREATE TABLE IF NOT EXISTS escalations (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients(id),
    campaign_id INTEGER REFERENCES campaigns(id),
    customer_id INTEGER REFERENCES customers(id),
    category TEXT NOT NULL,
    summary TEXT NOT NULL,
    inbound_message_id INTEGER REFERENCES messages(id),
    routed_email TEXT NOT NULL,
    routed_sms TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS emails (
    id INTEGER PRIMARY KEY,
    client_id INTEGER,
    campaign_id INTEGER,
    to_addr TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL,
    dry_run INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

-- Approval gate: a campaign text cannot exist without an approval of the exact current packet.
CREATE TRIGGER IF NOT EXISTS gate_requires_approval
BEFORE INSERT ON messages
WHEN NEW.direction = 'out' AND NEW.kind IN ('initial', 'followup')
 AND NOT EXISTS (
    SELECT 1 FROM approvals a JOIN campaigns c ON c.id = a.campaign_id
    WHERE a.campaign_id = NEW.campaign_id AND c.packet_hash <> '' AND a.packet_hash = c.packet_hash
 )
BEGIN
    SELECT RAISE(ABORT, 'APPROVAL_GATE: no owner approval on record for this campaign packet');
END;

-- Campaign texts only for active campaigns.
CREATE TRIGGER IF NOT EXISTS gate_campaign_active
BEFORE INSERT ON messages
WHEN NEW.direction = 'out' AND NEW.kind IN ('initial', 'followup')
 AND (SELECT status FROM campaigns WHERE id = NEW.campaign_id) <> 'active'
BEGIN
    SELECT RAISE(ABORT, 'CAMPAIGN_NOT_ACTIVE');
END;

-- Contact limit: one initial and one follow-up per customer per campaign; follow-up needs an initial.
CREATE TRIGGER IF NOT EXISTS limit_two_per_campaign
BEFORE INSERT ON messages
WHEN NEW.direction = 'out' AND NEW.kind IN ('initial', 'followup')
 AND (
    EXISTS (SELECT 1 FROM messages m WHERE m.campaign_id = NEW.campaign_id
            AND m.customer_id = NEW.customer_id AND m.direction = 'out' AND m.kind = NEW.kind
            AND m.status <> 'failed')
    OR (NEW.kind = 'followup' AND NOT EXISTS (
            SELECT 1 FROM messages m WHERE m.campaign_id = NEW.campaign_id
            AND m.customer_id = NEW.customer_id AND m.direction = 'out' AND m.kind = 'initial'))
 )
BEGIN
    SELECT RAISE(ABORT, 'CONTACT_LIMIT: customer already has this campaign text');
END;

-- Daily batch cap per client.
CREATE TRIGGER IF NOT EXISTS limit_daily_cap
BEFORE INSERT ON messages
WHEN NEW.direction = 'out' AND NEW.kind IN ('initial', 'followup')
 AND (SELECT COUNT(*) FROM messages m WHERE m.client_id = NEW.client_id AND m.direction = 'out'
      AND m.kind IN ('initial', 'followup') AND m.et_date = NEW.et_date AND m.status <> 'failed') >= 200
BEGIN
    SELECT RAISE(ABORT, 'DAILY_CAP: 200 campaign texts already sent today for this client');
END;

-- Only numbers from the client's own imported list.
CREATE TRIGGER IF NOT EXISTS only_imported_numbers
BEFORE INSERT ON messages
WHEN NEW.direction = 'out' AND NEW.kind <> 'office_alert'
 AND NOT EXISTS (SELECT 1 FROM customers cu WHERE cu.id = NEW.customer_id
                 AND cu.client_id = NEW.client_id AND cu.phone = NEW.to_number)
BEGIN
    SELECT RAISE(ABORT, 'LIST_ONLY: destination is not on this client''s imported customer list');
END;

-- Office alerts only to the client's stored office number.
CREATE TRIGGER IF NOT EXISTS office_alert_destination
BEFORE INSERT ON messages
WHEN NEW.direction = 'out' AND NEW.kind = 'office_alert'
 AND NOT EXISTS (SELECT 1 FROM clients c WHERE c.id = NEW.client_id AND c.office_sms = NEW.to_number)
BEGIN
    SELECT RAISE(ABORT, 'OFFICE_ONLY: office alerts go only to the client office number');
END;

-- STOP is permanent and global. Only a gas/CO safety reply may reach an opted-out number.
CREATE TRIGGER IF NOT EXISTS honor_opt_out
BEFORE INSERT ON messages
WHEN NEW.direction = 'out' AND NEW.kind NOT IN ('safety', 'office_alert')
 AND EXISTS (SELECT 1 FROM opt_outs o WHERE o.phone = NEW.to_number)
BEGIN
    SELECT RAISE(ABORT, 'OPTED_OUT: number replied STOP');
END;
"""


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or config.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)  # autocommit; explicit BEGIN when needed
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)




def one(conn, sql, *args):
    return conn.execute(sql, args).fetchone()


def all_(conn, sql, *args):
    return conn.execute(sql, args).fetchall()
