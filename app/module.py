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
    except WorldError:
        return None
    except Exception:
        return None


def _code(exc):
    try:
        code = exc.code
    except AttributeError:
        code = "error"
    return str(code) if code else "error"


def fetch(event, reading, read):
    ticket_id = event["payload"]["ticket_id"]
    facts = {"ticket_id": ticket_id, "ticket": None, "tickets": [], "payments": None, "missing": []}
    if reading is None:
        facts["missing"].append("reading")
        return facts
    try:
        facts["ticket"] = read("helpdesk_get_ticket", ticket_id=ticket_id)
    except WorldError as exc:
        facts["missing"].append("ticket:" + _code(exc))
        return facts
    wrap = facts["ticket"] or {}
    ticket = wrap.get("ticket") or {}
    if wrap.get("merged_into"):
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
        if isinstance(found, str):
            found = [found]
        for tid in found or []:
            if isinstance(tid, dict):
                tid = tid.get("ticket_id") or tid.get("id")
            if tid and tid not in ids:
                ids.append(tid)
    if ticket_id not in ids:
        ids.append(ticket_id)
    tickets = []
    for tid in ids:
        if not isinstance(tid, str):
            continue
        try:
            got = read("helpdesk_get_ticket", ticket_id=tid)
        except WorldError:
            continue
        if got:
            tickets.append(got)
    facts["tickets"] = tickets

    order_id = ticket.get("order_id")
    if order_id:
        try:
            facts["payments"] = read("payments_get", order_id=order_id)
        except WorldError as exc:
            facts["missing"].append("payments:" + _code(exc))
    else:
        facts["missing"].append("payments:no_order")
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


def _approvals_post(ticket_id, text):
    return Action(
        tool="teamchat_post",
        args={"channel": "approvals", "text": text},
        key=["approvals", ticket_id],
    )


def _parse_amount(text):
    if not text:
        return None
    cleaned = str(text).replace(",", "")
    cleaned = re.sub(r"\$\s*", "", cleaned)
    for match in re.finditer(r"(\d+(?:\.\d{1,2})?)", cleaned):
        raw = match.group(1)
        if "." in raw:
            whole, frac = raw.split(".", 1)
            frac = (frac + "00")[:2]
            return int(whole) * 100 + int(frac)
        return int(raw) * 100
    return None


def _wrap_ticket(ticket_wrap):
    if not isinstance(ticket_wrap, dict):
        return {}, {}
    inner = ticket_wrap.get("ticket")
    if not isinstance(inner, dict):
        inner = {}
    return ticket_wrap, inner


def decide(event, facts, reading):
    payload = event.get("payload") or {}
    ticket_id = payload.get("ticket_id") or facts.get("ticket_id") or ""
    if not ticket_id:
        return Decision(actions=[], summary="no ticket in event", clauses=["R1", "R2"])

    missing = facts.get("missing") or []

    if reading is None:
        return _hand_to_person(ticket_id, "A colleague will help with your request.", ["R1", "R2"])

    ticket_wrap = facts.get("ticket")
    if not isinstance(ticket_wrap, dict):
        for m in missing:
            if str(m).endswith(":not_found"):
                return Decision(actions=[], summary="ticket not found", clauses=["R1", "R2"])
        return _hand_to_person(ticket_id, "A colleague will help with your request.", ["R1", "R2"])

    wrap, ticket = _wrap_ticket(ticket_wrap)
    if wrap.get("merged_into"):
        return Decision(actions=[], summary="duplicate already merged", clauses=["R1", "R2"])
    if ticket.get("status") in ("solved", "closed"):
        return Decision(actions=[], summary="ticket already closed", clauses=["R1", "R2"])

    entries = [e for e in (facts.get("tickets") or []) if isinstance(e, dict)]
    order_id = ticket.get("order_id")
    same_order = [e for e in entries if _wrap_ticket(e)[1].get("order_id") == order_id]
    if not same_order:
        same_order = [wrap]
    same_order.sort(
        key=lambda e: (
            _wrap_ticket(e)[1].get("created_at") or "",
            e.get("ticket_id") or "",
        )
    )
    primary = (same_order[0] or {}).get("ticket_id")
    if primary and ticket_id != primary:
        merge = Action(
            tool="helpdesk_merge",
            args={"ticket_id": ticket_id, "into_ticket_id": primary},
            key=["merge", ticket_id, primary],
        )
        return Decision(actions=[merge], summary=f"merged duplicate into {primary}", clauses=["R1", "R2"])

    requested = _parse_amount(wrap.get("text"))
    if requested is None or requested <= 0:
        return _ask(
            ticket_id,
            "Please reply with the amount you would like refunded, in whole cents.",
            ["R1", "R2"],
        )

    payments = facts.get("payments")
    if not isinstance(payments, dict):
        return _ask(
            ticket_id,
            "We could not confirm the payment for this order. Please reply with your order number.",
            ["R1"],
        )
    try:
        remaining = int(payments.get("remaining") or 0)
    except (TypeError, ValueError):
        remaining = 0
    paid = payments.get("paid")
    limit = remaining
    if paid is not None:
        try:
            limit = min(limit, int(paid))
        except (TypeError, ValueError):
            pass
    payable = min(requested, max(limit, 0))

    if payable <= 0:
        return Decision(
            actions=[
                _reply(ticket_id, "There is nothing left to refund on this order.", ["R1", "R2"]),
                _status(ticket_id, "solved"),
            ],
            summary="nothing left to refund",
            clauses=["R1", "R2"],
        )

    refund = Action(
        tool="payments_refund",
        args={
            "order_id": order_id or "",
            "amount": payable,
            "reason": f"Customer request on {ticket_id}",
        },
        key=["refund", ticket_id, order_id or ""],
    )
    note = ""
    if payable < requested:
        note = ", as that is all that remains on the order"
    post = _approvals_post(
        ticket_id,
        f"Refund of {usd(payable)} on order {order_id} for ticket {ticket_id} (rules R1, R2).",
    )
    done = [
        refund,
        post,
        _reply(ticket_id, f"We refunded {usd(payable)} to your original payment method{note}.", ["R1", "R2"]),
        _status(ticket_id, "solved"),
    ]
    return Decision(actions=done, summary=f"refunded {usd(payable)}", clauses=["R1", "R2"])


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


def on_error(event, message):
    payload = event.get("payload") or {}
    ticket_id = payload.get("ticket_id")
    if not ticket_id:
        return Decision(actions=[], summary="could not handle case: no ticket", clauses=[])
    return Decision(
        actions=[
            _reply(ticket_id, "A colleague will look into this and reply shortly.", []),
            _status(ticket_id, "with_person"),
        ],
        summary="handed to a person after an error",
        clauses=[],
    )
