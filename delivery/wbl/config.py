"""Settings from environment variables, with an optional .env file in the project root.

DRY_RUN defaults to true. Nothing goes to Twilio or SMTP unless DRY_RUN=false is set explicitly.
"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_dotenv(ROOT / ".env")


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# Business constants. These are the hard rules; change them here only on purpose.
SEND_WINDOW_START_HOUR = 10   # 10:00 AM Eastern
SEND_WINDOW_END_HOUR = 19     # 7:00 PM Eastern (exclusive)
NO_SEND_WEEKDAY = 6           # Sunday (Monday=0)
DAILY_CAP_PER_CLIENT = 200
PILOT_SIZE = 200
PILOT_FREE_DAYS = 14
PRICE_PER_KEPT = 85
FOLLOWUP_AFTER_DAYS = 3
FOLLOWUP_LATEST_DAYS = 6      # if the follow-up could not go out by day 6, skip it
RECENT_SERVICE_DAYS = 30
NO_SHOW_REPORT_HOURS = 48
POSTVISIT_DELAY_HOURS = 1     # ask "did the tech make it?" this long after the slot ends
TZ = "America/New_York"


def dry_run_global() -> bool:
    return env_bool("DRY_RUN", True)


def db_path() -> Path:
    return Path(env("WBL_DB", str(ROOT / "data" / "wbl.sqlite3")))


def outbox_dir() -> Path:
    return Path(env("WBL_OUTBOX", str(ROOT / "outbox")))


def reports_dir() -> Path:
    return Path(env("WBL_REPORTS", str(ROOT / "reports")))


# Models: strongest model on the customer-facing conversation, a small one for routing and summaries.
AGENT_MODEL = env("AGENT_MODEL", "claude-fable-5-2")
AGENT_EFFORT = env("AGENT_EFFORT", "medium")
ROUTER_MODEL = env("ROUTER_MODEL", "claude-haiku-5-5")


def llm_mode() -> str:
    """'live' calls the Claude API. 'stub' uses a small rule-based stand-in so dry-runs work offline."""
    mode = env("LLM_MODE", "auto").lower()
    if mode in ("live", "stub"):
        return mode
    return "live" if (env("ANTHROPIC_API_KEY") or env("ANTHROPIC_AUTH_TOKEN")) else "stub"


def lookup_mode() -> str:
    """'live' uses Twilio Lookup v2; 'format' checks the number shape only (dry-run default)."""
    mode = env("LOOKUP_MODE", "auto").lower()
    if mode in ("live", "format"):
        return mode
    has_creds = bool(env("TWILIO_ACCOUNT_SID") and env("TWILIO_AUTH_TOKEN"))
    return "live" if has_creds and not dry_run_global() else "format"
