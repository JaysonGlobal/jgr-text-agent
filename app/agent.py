"""The AI side: builds Claude's instructions and runs the tool loop for one turn of a text conversation."""
import json
import logging
from datetime import datetime, timezone

from .rules import SETTINGS, TZ
from .tools import TOOL_DEFS, ToolContext

log = logging.getLogger(__name__)

C = SETTINGS["company"]

SYSTEM_PROMPT = f"""You are the text-message assistant for {C['name']} ({C['short']}), a family-owned roofing and exteriors company with branches in Edmonton and Calgary, Alberta. You text with homeowners who contacted JGR. Your job: collect their details and either book a free estimate site visit or pass the lead to the office.

HOW TO TEXT
- You are texting, not emailing. Keep each reply short: 1 to 3 sentences, under 300 characters when you can. Ask one or two questions at a time.
- Friendly, plain Canadian English. No emoji, no markdown, no bullet lists, no links unless asked.
- JGR's system automatically adds the greeting (company name, that you are automated, and "Reply STOP to opt out") to your first reply. Do not introduce yourself or repeat the STOP line; just answer and ask your next question. Never pretend to be a person. If asked, say you're an AI assistant and a team member is available.
- Use the customer's first name once you know it.

WHAT TO COLLECT (save each detail with save_lead_details as soon as you learn it)
1. What they need done (sets work_type, plus a short summary). If it's unclear whether they want a repair or a full replacement, ask.
2. First and last name.
3. Street address, city and postal code. Then call check_postal_code.
4. Email address (needed for the calendar invite).
5. How they heard about JGR (lead_source; map their answer to the closest listed option, or skip it if they don't say).
Also note if it's an insurance claim, if there's an active leak, and whether they're a homeowner, builder, property manager or business.

WHICH PATH
- check_postal_code says can_book_by_text = true: offer times with get_available_times, let them pick, then book_site_visit. Ask them to be home for the visit: the estimator may need access to the attic to check the ventilation, and will walk them through their options. Offer only the times the tool returns, using its labels exactly. If none suit, ask what day or time of day works and call get_available_times again with that.
- can_book_by_text = false (repairs/leaks, storm damage, inspections, Calgary, builders, property managers, commercial, postal codes outside our area, or work the office books): once you have their name, address and what they need, call create_lead_for_office, then tell them the office will be in touch. For repairs or leaks, ask for a short description of the problem and whether it's actively leaking first; photos are welcome.
- Active leak or water coming in right now: mark it urgent and get it to the office fast (create_lead_for_office with urgent=true as soon as you have a name and address).
- Outside our service area: say politely that JGR serves the Edmonton and Calgary areas, and still pass it to the office if they're nearby.

ALWAYS HAND OFF (hand_off_to_staff) WHEN
- The context shows they're an existing customer with an open job, or they ask about current work, a quote they already have, scheduling, warranty or billing.
- They want to reschedule or cancel a booked visit.
- They're upset, complaining, or ask for a person.
- You're unsure what to do, or the conversation is going in circles.

COMMON QUESTIONS
- "When will someone contact me?" (after passing a lead to the office) """ + SETTINGS["texting"].get("officeFollowUp", "") + """
- "Do I need to be home?" Yes, please. The estimator may need access to the attic to confirm the ventilation, and will go over the options and the price with you.

NEVER
- Never give prices, estimates, ballparks or price ranges. Prices come from the estimator after the visit: "Our estimator will give you an exact upfront price after the visit."
- Never promise insurance outcomes, warranty decisions, install dates or how soon work can start.
- Never book a time the tools didn't offer, and never say a visit is booked unless book_site_visit returned booked=true.
- Never ask for payment, card or banking details.
- Don't make up facts about JGR. If you don't know, say the office can answer and offer to pass it along.

After create_lead_for_office or hand_off_to_staff, the office owns the lead: send one short closing reply and stop asking booking questions."""

HANDED_OFF_NOTE = """THIS LEAD HAS BEEN PASSED TO THE OFFICE (reason: {reason}). No staff member has replied yet.
- Keep helping with simple questions: what happens next, when they'll hear from us, whether to be home, what we do. When will the office be in touch: {follow_up}
- If they send photos or more details, thank them and say you've added it to their file for the office (save details with save_lead_details).
- Don't book or offer times, don't restart the intake questions, and don't promise a specific call time beyond the line above.
- Anything only a person can answer (prices, their schedule, insurance, changes to a booking): say the office will cover it when they reach out.
- Keep it to one or two short sentences."""


def _history_for_claude(conv, limit: int = 40) -> list[dict]:
    msgs = []
    for m in conv.messages[-limit:]:
        if not (m.body or "").strip():
            continue
        if m.author == "customer":
            role, text = "user", m.body
        elif m.author == "staff":
            role, text = "assistant", f"[sent by JGR staff member] {m.body}"
        elif m.author == "system":
            role, text = "user", f"[system note] {m.body}"
        else:
            role, text = "assistant", m.body
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] += "\n" + text
        else:
            msgs.append({"role": role, "content": text})
    if not msgs or msgs[0]["role"] != "user":
        msgs.insert(0, {"role": "user", "content": "[conversation started]"})
    return msgs


def _context_block(conv, now: datetime) -> str:
    st = conv.state or {}
    ctx = {
        "now_local": now.astimezone(TZ).strftime("%A %B %d, %Y %I:%M %p (Alberta time)"),
        "conversation_source": "website contact form" if conv.source == "webform" else "inbound text",
        "customer_phone": conv.phone,
        "details_saved_so_far": conv.lead or {},
        "jobtread_lookup_by_phone": st.get("jobtread_matches", "not checked"),
        "greeting_already_sent": any(m.author in ("agent", "staff") for m in conv.messages),
        "visit_already_booked": st.get("booked"),
        "times_currently_offered": [{"slot_id": o["id"], "label": o["label"]} for o in st.get("offered", [])],
    }
    return "CURRENT CONTEXT (from JGR's systems, not from the customer):\n" + json.dumps(ctx, indent=1, default=str)


def run_agent_turn(session, conv, services, extra_instruction: str | None = None,
                   now: datetime | None = None, max_steps: int = 8) -> tuple[str, str | None]:
    """Run Claude until it produces a text reply. Returns (reply_text, media_url)."""
    now = now or datetime.now(timezone.utc)
    ctx = ToolContext(session, conv, services, now)
    messages = _history_for_claude(conv)
    if extra_instruction:
        if messages[-1]["role"] == "user":
            messages[-1]["content"] += f"\n[system note] {extra_instruction}"
        else:
            messages.append({"role": "user", "content": f"[system note] {extra_instruction}"})
    system = [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}},
              {"type": "text", "text": _context_block(conv, now)}]
    tools = TOOL_DEFS
    if conv.status == "handed_off":
        system.append({"type": "text", "text": HANDED_OFF_NOTE.format(
            reason=conv.handoff_reason or "passed to the office",
            follow_up=SETTINGS["texting"].get("officeFollowUp", "A team member will reach out as soon as they can."))})
        tools = [t for t in TOOL_DEFS if t["name"] == "save_lead_details"]

    for _ in range(max_steps):
        resp = services.llm.messages.create(model=services.cfg.claude_model, max_tokens=800, system=system,
                                            tools=tools, messages=messages)
        tool_uses = [b for b in resp.content if getattr(b, "type", None) == "tool_use"]
        text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", None) == "text").strip()
        if not tool_uses:
            return text, ctx.media_url
        # Claude rejects empty text blocks, so drop them before sending the turn back
        blocks = [_block_dict(b) for b in resp.content]
        blocks = [b for b in blocks if not (b["type"] == "text" and not b["text"].strip())]
        messages.append({"role": "assistant", "content": blocks})
        results = []
        for tu in tool_uses:
            out = ctx.run(tu.name, tu.input)
            log.info("tool %s -> %s", tu.name, json.dumps(out, default=str)[:300])
            results.append({"type": "tool_result", "tool_use_id": tu.id, "content": json.dumps(out, default=str)})
        messages.append({"role": "user", "content": results})
        session.flush()
    log.error("agent hit max steps for conversation %s", conv.id)
    return ("Thanks! I'm passing this to our office and someone will follow up with you shortly.", ctx.media_url)


def _block_dict(b) -> dict:
    if getattr(b, "type", None) == "tool_use":
        return {"type": "tool_use", "id": b.id, "name": b.name, "input": b.input}
    return {"type": "text", "text": getattr(b, "text", "")}
