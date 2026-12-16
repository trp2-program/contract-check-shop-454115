import re

from runtime.contract import Action, Approval, Decision
from runtime.helpers import usd
from runtime.world import WorldError


def customer_text(event, read):
    kind = event.get("kind") or ""
    if not kind.startswith("ticket."):
        return None
    try:
        return read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"])["text"]
    except (WorldError, KeyError, TypeError):
        return None


def _code(exc):
    code = None
    try:
        code = exc.code
    except AttributeError:
        code = None
    return str(code) if code else "error"


def fetch(event, reading, read):
    ticket_id = event["payload"]["ticket_id"]
    facts = {"ticket_id": ticket_id, "ticket": None, "tickets": [], "payments": None, "missing": []}
    if reading is None:
        facts["missing"].append("reading")
        return facts
    try:
        got = read("helpdesk_get_ticket", ticket_id=ticket_id)
    except WorldError as exc:
        facts["missing"].append("ticket:" + _code(exc))
        return facts
    if not isinstance(got, dict):
        facts["missing"].append("ticket:not_found")
        return facts
    facts["ticket"] = got
    ticket = got.get("ticket") or {}
    if got.get("merged_into"):
        return facts
    if ticket.get("status") in ("solved", "closed"):
        return facts

    ids = []
    for query in (ticket.get("order_id"), ticket.get("customer_id")):
        if not query:
            continue
        try:
            found = read("helpdesk_search", query=query)
        except WorldError:
            found = None
        for tid in found or []:
            if tid not in ids:
                ids.append(tid)
    if ticket_id not in ids:
        ids.append(ticket_id)
    tickets = []
    for tid in ids:
        try:
            item = read("helpdesk_get_ticket", ticket_id=tid)
        except WorldError:
            continue
        if isinstance(item, dict) and item.get("ticket"):
            tickets.append(item)
    facts["tickets"] = tickets

    order_id = ticket.get("order_id")
    if not order_id:
        facts["missing"].append("payments:no_order")
    else:
        try:
            facts["payments"] = read("payments_get", order_id=order_id)
        except WorldError as exc:
            facts["missing"].append("payments:" + _code(exc))
    return facts


def _reply(ticket_id, text, rules):
    suffix = f" (rules {', '.join(rules)})" if rules else ""
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": f"{text}{suffix}\nContract Check Shop"},
        key=["reply", ticket_id],
    )


def _status(ticket_id, status):
    return Action(
        tool="helpdesk_set_status",
        args={"ticket_id": ticket_id, "status": status},
        key=["status", ticket_id, status],
    )


def _parse_amount(text):
    if not text:
        return None
    cleaned = str(text).replace(",", "")
    for match in re.finditer(r"-?\d+(?:\.\d+)?", cleaned):
        raw = match.group(0)
        if raw.startswith("-"):
            continue
        if "." in raw:
            whole, frac = raw.split(".", 1)
            if set(frac) - {"0"}:
                continue
            return int(whole) * 100
        return int(raw)
    return None


def _ask(ticket_id, text, rules):
    return Decision(
        actions=[_reply(ticket_id, text, rules), _status(ticket_id, "waiting_on_customer")],
        summary="waiting on customer",
        clauses=list(rules),
    )


def _hand_to_person(ticket_id, why, rules):
    return Decision(
        actions=[_reply(ticket_id, why, rules), _status(ticket_id, "with_person")],
        summary=why,
        clauses=list(rules),
    )


def decide(event, facts, reading):
    facts = facts or {}
    ticket_id = event["payload"]["ticket_id"]
    missing = facts.get("missing") or []

    if reading is None:
        return _hand_to_person(ticket_id, "Your message could not be read; a colleague will help.", ["R1"])

    ticket_wrap = facts.get("ticket")
    if not isinstance(ticket_wrap, dict):
        for m in missing:
            if m.endswith(":not_found"):
                return Decision(actions=[], summary="nothing to do; ticket not found", clauses=["R1"])
        return _hand_to_person(ticket_id, "The ticket could not be loaded; a colleague will help.", ["R1"])

    if ticket_wrap.get("merged_into"):
        return Decision(actions=[], summary="duplicate already merged", clauses=["R1"])
    ticket = ticket_wrap.get("ticket") or {}
    if ticket.get("status") in ("solved", "closed"):
        return Decision(actions=[], summary="ticket already closed", clauses=["R1"])

    entries = [e for e in (facts.get("tickets") or []) if isinstance(e, dict) and isinstance(e.get("ticket"), dict)]
    if not entries:
        entries = [ticket_wrap]
    same_order = [e for e in entries if (e.get("ticket") or {}).get("order_id") == ticket.get("order_id")]
    if not same_order:
        same_order = [ticket_wrap]
    same_order.sort(key=lambda e: ((e.get("ticket") or {}).get("created_at") or "", e.get("ticket_id") or ""))
    primary = same_order[0].get("ticket_id")
    if ticket_id != primary:
        merge = Action(
            tool="helpdesk_merge",
            args={"ticket_id": ticket_id, "into_ticket_id": primary},
            key=["merge", ticket_id, primary],
        )
        return Decision(actions=[merge], summary=f"merged duplicate into {primary}", clauses=["R1"])

    requested = _parse_amount(ticket_wrap.get("text"))
    if requested is None or requested <= 0:
        return _ask(ticket_id, "Please reply with the amount you would like refunded, in whole cents.", ["R1"])

    payments = facts.get("payments")
    if not isinstance(payments, dict):
        return _ask(
            ticket_id,
            "We could not confirm the payment for this order; please confirm the order number.",
            ["R1"],
        )
    remaining = int(payments.get("remaining") or 0)
    payable = min(requested, remaining)

    if payable == 0:
        return Decision(
            actions=[
                _reply(ticket_id, "No further refund is available on this order.", ["R1"]),
                _status(ticket_id, "solved"),
            ],
            summary="nothing left to refund",
            clauses=["R1"],
        )

    refund = Action(
        tool="payments_refund",
        args={
            "order_id": ticket.get("order_id"),
            "amount": payable,
            "reason": f"Customer request on {ticket_id}",
        },
        key=["refund", ticket_id, ticket.get("order_id") or ""],
    )
    note = " (that is the most remaining on this order)" if requested > remaining else ""
    done = [
        refund,
        _reply(ticket_id, f"We refunded {usd(payable)} to your original payment method{note}.", ["R1"]),
        _status(ticket_id, "solved"),
    ]
    return Decision(actions=done, summary=f"refunded {usd(payable)}", clauses=["R1"])


def on_error(event, message):
    ticket_id = event["payload"]["ticket_id"]
    return Decision(
        actions=[
            _reply(ticket_id, "A colleague will look into this and reply shortly.", []),
            _status(ticket_id, "with_person"),
        ],
        summary="handed to a person after an error",
        clauses=[],
    )
