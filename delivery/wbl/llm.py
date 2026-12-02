"""Claude API calls. Two roles:

- router (small model, ROUTER_MODEL): tags each inbound text and writes one-line office summaries.
- agent (strongest model, AGENT_MODEL): writes the customer-facing reply and picks a booking action.

LLM_MODE=stub swaps both for a small rule-based stand-in so dry-runs and tests work offline.
"""
import json
import logging
import re

from wbl import config

log = logging.getLogger("wbl.llm")

ROUTER_CATEGORIES = ["safety", "booking", "escalate", "visit_kept", "visit_not_kept", "visit_unclear"]
ESCALATION_TYPES = ["none", "no_heat_or_cooling", "leak", "complaint", "billing", "warranty", "quote",
                    "technical_question", "wants_person", "other"]
AGENT_ACTIONS = ["none", "book", "reschedule", "cancel", "confirm_address", "decline", "maybe_later", "escalate"]

ROUTER_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": ROUTER_CATEGORIES},
        "escalation_type": {"type": "string", "enum": ESCALATION_TYPES},
    },
    "required": ["category", "escalation_type"],
    "additionalProperties": False,
}

AGENT_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "action": {"type": "string", "enum": AGENT_ACTIONS},
        "slot_id": {"type": "integer"},
        "address": {"type": "string"},
        "escalation_reason": {"type": "string"},
    },
    "required": ["reply", "action", "slot_id", "address", "escalation_reason"],
    "additionalProperties": False,
}

ROUTER_SYSTEM = """You sort inbound text messages for a home-services appointment booking line.
Return one category:
- safety: any mention or hint of a gas smell, rotten-egg smell, gas leak, or a carbon monoxide (CO) alarm or detector going off.
- visit_kept / visit_not_kept / visit_unclear: ONLY when the context says we asked whether the technician made it out. visit_kept means the tech arrived AND the customer was home. visit_not_kept means nobody came or the customer was not home. Anything else is visit_unclear.
- escalate: no heat, no cooling, no hot water, a leak or water damage, a complaint or bad experience, billing or invoices, warranty, a request for a quote or estimate, a technical or diagnostic question, or asking for a person, manager, or call back. Also anything unrelated to booking this visit.
- booking: yes, no, maybe later, picking or moving a time, cancelling, confirming or correcting the address, asking if they are talking to a bot or AI, or asking about the visit price, what the visit includes, or how long it takes.
If a message mixes booking with an escalation topic, choose escalate. Set escalation_type to the closest match, or "none"."""


# Models that accept the server-side refusal fallback parameter.
_FALLBACK_MODELS = ("claude-fable-5", "claude-mythos-5", "claude-opus-5", "claude-sonnet-5-5")


def _client():
    import anthropic

    return anthropic.Anthropic(max_retries=3, timeout=60.0)


def _json_call(model: str, system, user: str, schema: dict, effort: str, max_tokens: int, fallbacks: bool) -> dict:
    client = _client()
    kwargs = dict(
        model=model,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
    )
    if fallbacks:
        resp = client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
    else:
        resp = client.messages.create(**kwargs)
    if resp.stop_reason == "refusal":
        raise RuntimeError("model declined")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("model output was cut off")
    text = next(b.text for b in resp.content if b.type == "text")
    return json.loads(text)


# ---------------------------------------------------------------------------------------------- router

def route(message: str, context: str) -> dict:
    if config.llm_mode() == "stub":
        return _stub_route(message, context)
    try:
        return _json_call(config.ROUTER_MODEL, ROUTER_SYSTEM, f"Context: {context}\n\nMessage: {message}",
                          ROUTER_SCHEMA, "low", 2000, fallbacks=False)
    except Exception:
        log.exception("Router failed; escalating to be safe")
        return {"category": "escalate", "escalation_type": "other"}


def summarize(message: str, context: str, category: str) -> str:
    """One-line summary for the office."""
    if config.llm_mode() == "stub":
        return f"{category}: \"{message.strip()[:140]}\""
    try:
        client = _client()
        resp = client.messages.create(
            model=config.ROUTER_MODEL, max_tokens=2000,
            system="Write ONE line (max 25 words) for a contractor's office: what the customer needs and why "
                   "they should be called. Plain text, no preamble.",
            messages=[{"role": "user", "content": f"Category: {category}\nContext: {context}\nCustomer text: {message}"}],
            output_config={"effort": "low"},
        )
        text = " ".join(b.text for b in resp.content if b.type == "text").strip()
        return text.splitlines()[0][:300] if text else f"{category}: {message[:140]}"
    except Exception:
        log.exception("Summary failed")
        return f"{category}: \"{message.strip()[:140]}\""


# ----------------------------------------------------------------------------------------------- agent

def agent_system_prompt(client) -> str:
    """Stable per client, so it caches. Changes only when the approved offer changes."""
    return f"""You are the text-message booking concierge for {client['company_name']}, a {client['trade']} company. You are an AI concierge working for {client['company_name']}. You are texting past customers of {client['company_name']} about this approved offer:

OFFER: {client['offer_text']}
Visit price: {client['visit_price']}
What the visit includes: {client['visit_includes']}
How long it takes: {client['visit_duration']}

Your only job is booking this visit. You may:
- handle yes / no / maybe later
- offer the open time slots listed in the request, book the one the customer picks, or move a booked visit to another open slot, or cancel it
- confirm or correct the service address
- answer questions that the offer above already answers (price of the visit, what it includes, how long it takes)

Honesty: if anyone asks whether they are talking to a bot, AI, or a real person, say plainly that you are an AI concierge working for {client['company_name']}. Never claim or imply you are a person. Never invent facts, prices, discounts, or availability that are not given to you.

Anything else must be escalated with action "escalate": no heat or cooling, leaks, complaints, billing, warranty, quotes or estimates, technical or diagnostic questions, questions the offer does not answer, or anyone asking for a person. Do not try to help with those yourself.

Booking rules:
- Only offer slots from the OPEN SLOTS list, by their label. Never offer a time that is not listed.
- When the customer clearly picks a slot, use action "book" (or "reschedule" if they already have a booking) with that slot_id. The system sends the confirmation text, so keep your reply short.
- If they say yes but have not picked a time, reply with up to 3 open slots and ask which works (action "none").
- If the customer gives a different service address, put it in "address". If they confirm the address on file, use action "confirm_address".
- "No" or "not interested": action "decline", reply with one short polite line. "Maybe later": action "maybe_later", one short line, do not push.
- If no slots are open, say the office will reach out with times and use action "escalate" with reason "no open slots".

Style: plain SMS, friendly and brief, under 300 characters, no emojis, no links, no markdown. Sign nothing. Do not repeat the opt-out line.

Output fields: reply (the text to send), action, slot_id (0 if none), address ("" if none), escalation_reason ("" unless escalating)."""


def agent_turn(client, user_block: str) -> dict:
    if config.llm_mode() == "stub":
        return _stub_agent(user_block)
    system = [{"type": "text", "text": agent_system_prompt(client), "cache_control": {"type": "ephemeral"}}]
    try:
        result = _json_call(config.AGENT_MODEL, system, user_block, AGENT_SCHEMA, config.AGENT_EFFORT, 16000,
                            fallbacks=config.AGENT_MODEL.startswith(_FALLBACK_MODELS))
    except Exception:
        log.exception("Agent call failed; escalating")
        return {"reply": "", "action": "escalate", "slot_id": 0, "address": "",
                "escalation_reason": "automated reply unavailable"}
    if result.get("action") not in AGENT_ACTIONS:
        result["action"] = "escalate"
    return result


# ------------------------------------------------------------------------------------------------ stub
# Deterministic stand-in used when no API key is set (LLM_MODE=stub). Covers the dry-run demo and tests.
# It is deliberately conservative: anything it does not recognise escalates.

_ESCALATE_WORDS = {
    "no_heat_or_cooling": r"\bno heat\b|\bno (?:ac|a/c|air|cooling|hot water)\b|not (?:heating|cooling)|furnace (?:is )?out",
    "leak": r"\bleak|flood|water (?:everywhere|damage)|burst",
    "complaint": r"complain|terrible|awful|unhappy|not happy|angry|ripped off|never again|rude|worst|still broken|didn't fix",
    "billing": r"\bbill(?:ed|ing)?\b|invoice|charge[ds]?\b|refund|overcharg",
    "warranty": r"warrant",
    "quote": r"\bquote\b|estimate|how much (?:for|to|would) (?:a |the )?(?:new|replace|install)",
    "wants_person": r"real person|human|talk to (?:someone|somebody|a person)|call me|manager|speak (?:to|with)",
    "technical_question": r"\bwhy (?:is|does)\b|making (?:a )?noise|error code|short.?cycl|thermostat (?:is|isn)",
}


def _stub_route(message: str, context: str) -> dict:
    m = message.lower()
    if "asked whether the technician" in context:
        if re.search(r"\bno\b|nobody|no one|never (?:came|showed)|didn'?t (?:come|show)|wasn'?t home|not home", m):
            return {"category": "visit_not_kept", "escalation_type": "none"}
        if re.search(r"\byes\b|\byep\b|\byup\b|came|showed|great|thanks", m):
            return {"category": "visit_kept", "escalation_type": "none"}
        return {"category": "visit_unclear", "escalation_type": "none"}
    for kind, pattern in _ESCALATE_WORDS.items():
        if re.search(pattern, m):
            return {"category": "escalate", "escalation_type": kind}
    return {"category": "booking", "escalation_type": "none"}


def _stub_agent(user_block: str) -> dict:
    msg = user_block.rsplit("CUSTOMER'S NEW MESSAGE:", 1)[-1].strip().lower()
    slots = re.findall(r"slot_id=(\d+): ([^\n]+)", user_block)
    has_booking = "CURRENT BOOKING: none" not in user_block
    base = {"reply": "", "action": "none", "slot_id": 0, "address": "", "escalation_reason": ""}
    if re.search(r"\bbot\b|\bai\b|robot|real person\?|are you (?:a )?(?:person|human)", msg):
        return {**base, "reply": "I'm an AI concierge working for the company. Happy to get you booked, or the office can call you."}
    if re.search(r"\bnot interested\b|^no\b|no thanks|no thank you", msg):
        return {**base, "action": "decline", "reply": "No problem. Thanks for letting us know."}
    if re.search(r"maybe later|not right now|later|busy", msg):
        return {**base, "action": "maybe_later", "reply": "Totally fine. Just text back here whenever you're ready."}
    if re.search(r"(?:address|that's right|correct|yes that'?s it|same address)", msg) and has_booking and not re.search(r"move|resched|change|another|different time|instead", msg):
        return {**base, "action": "confirm_address", "reply": "Thanks, address confirmed. See you then."}
    if not slots:
        return {**base, "action": "escalate", "escalation_reason": "no open slots"}
    wants_move = bool(re.search(r"move|resched|change|another|different time|instead|can't make", msg))
    chosen = None
    for sid, label in slots:
        day = label.split()[0].lower()  # e.g. "thu"
        if re.search(rf"\b{day}", msg) or label.lower() in msg:
            chosen = int(sid)
            break
    if chosen is None and re.search(r"first|earliest|soonest", msg):
        chosen = int(slots[0][0])
    if chosen is not None:
        return {**base, "action": "reschedule" if has_booking else "book", "slot_id": chosen, "reply": "Done."}
    if wants_move and has_booking:
        options = "; ".join(label for _, label in slots[:3])
        return {**base, "reply": f"Sure. Open times: {options}. Which works?"}
    if re.search(r"\byes\b|\bsure\b|\byeah\b|\bok\b|sounds good|interested|book", msg):
        options = "; ".join(label for _, label in slots[:3])
        return {**base, "reply": f"Great. Open times: {options}. Which works best?"}
    return {**base, "action": "escalate", "escalation_reason": "stub could not classify the message"}
