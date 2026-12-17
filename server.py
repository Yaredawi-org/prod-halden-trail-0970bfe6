import json
import sys
import uuid
from datetime import datetime, timezone, timedelta

POLICY = {
    "test_mode_only": True,
    "idempotency_required": True,
    "standard_window_days": 14,
    "window_days": 14,
    "late_window_days": 60,
    "defect_window_days": 365,
    "approval_limit_usd": 300.0,
    "fee_usd": 0.0,
    "label_fee_usd": 0.0,
    "incomplete_deduction_pct": 0.0,
    "deduction_pct": 0.0,
    "late_credit_bonus_pct": 0.0,
    "bonus_pct": 0.0,
    "max_history_count": 3,
    "approval_channel": "#it-ops",
    "reply_signature": "\u2014 Automated Refund Bot",
    "loan_max_duration_days": 14,
    "hardware_approval_amount_usd": 300,
    "use_idempotency_key": True,
    "schedule_overdue_check": "daily",
    "virtual_now": "2026-12-15T11:00:00Z",
    "refund_amount_limit_usd": None,
    "refund_product_categories_excluded": [],
    "refund_time_window_days": None,
    "escalation_channels": ["#it-ops"],
}

ALLOWED_TOOLS = [
    "helpdesk_reply",
    "helpdesk_note",
    "helpdesk_set_status",
    "assets_assign_loan",
    "loans_list_active",
    "teamchat_request_approval",
    "teamchat_post",
]


def parse_iso(s):
    if s is None:
        return None
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def now_utc():
    return datetime.now(timezone.utc)


def policy_now(params):
    vn = params.get("virtual_now") or POLICY.get("virtual_now")
    return parse_iso(vn) if vn else now_utc()


def make_idempotency_key(kind, payload):
    return f"{kind}:{uuid.uuid4().hex}"


def call_world(tool_name, arguments, idempotency_key):
    if tool_name not in ALLOWED_TOOLS:
        raise ValueError(f"Tool not allowed: {tool_name}")
    msg = {
        "id": str(uuid.uuid4()),
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key,
        },
    }
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        raise RuntimeError("No response from world.call")
    return json.loads(line)


def handle_refund_request(params):
    payload = params.get("payload", {})
    amount = float(payload.get("amount_usd", 0) or 0)
    category = payload.get("category", "")
    requested_at = parse_iso(payload.get("requested_at"))
    ticket_id = payload.get("ticket_id", "unknown")
    customer = payload.get("customer", "unknown")
    now = policy_now(params)

    violations = []
    limit = POLICY.get("refund_amount_limit_usd")
    if limit is not None and amount > limit:
        violations.append(f"amount ${amount} exceeds limit ${limit}")
    excluded = POLICY.get("refund_product_categories_excluded") or []
    if category in excluded:
        violations.append(f"category {category} is excluded")
    window = POLICY.get("refund_time_window_days")
    if window is not None and requested_at is not None:
        if now - requested_at > timedelta(days=window):
            violations.append(f"request older than {window} days")

    if violations:
        key = make_idempotency_key("refund_escalated", payload)
        call_world("teamchat_post", {
            "channel": POLICY["escalation_channels"][0],
            "text": f"Refund escalated for ticket {ticket_id} ({customer}): ${amount:.2f}. Violations: {', '.join(violations)}",
        }, key)
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "escalated"}, make_idempotency_key("helpdesk_set_status", payload))
        return {"status": "rejected", "summary": f"v1 Refund of ${amount:.2f} for {ticket_id} rejected per policy: {', '.join(violations)}"}

    key = make_idempotency_key("refund_approved", payload)
    call_world("helpdesk_reply", {
        "ticket_id": ticket_id,
        "text": f"Your refund request for ${amount:.2f} has been approved and processed.{POLICY['reply_signature']}",
    }, key)
    call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "refunded"}, make_idempotency_key("helpdesk_set_status", payload))
    return {"status": "handled", "summary": f"v1 Refund of ${amount:.2f} for {ticket_id} approved per policy."}


def handle_loan_overdue(params):
    payload = params.get("payload", {})
    loans = payload.get("loans", [])
    now = policy_now(params)
    max_days = POLICY["loan_max_duration_days"]
    overdue = []
    for loan in loans:
        due = parse_iso(loan.get("due_at"))
        if due and now > due:
            overdue.append(loan)
    if overdue:
        for loan in overdue:
            key = make_idempotency_key("loan_overdue", loan)
            call_world("teamchat_post", {
                "channel": POLICY["approval_channel"],
                "text": f"Loan {loan.get('loan_id')} for {loan.get('assigned_to')} is overdue (due {loan.get('due_at')}).",
            }, key)
        return {"status": "handled", "summary": f"v1 Overdue check: {len(overdue)} loan(s) past {max_days}-day limit flagged in {POLICY['approval_channel']}."}
    return {"status": "handled", "summary": f"v1 Overdue check: no loans past {max_days}-day limit"}


def handle_ticket_created(params):
    payload = params.get("payload", {})
    ticket_id = payload.get("ticket_id", "unknown")
    key = make_idempotency_key("helpdesk_note", payload)
    call_world("helpdesk_note", {"ticket_id": ticket_id, "note": "Ticket received. Automated evaluation in progress."}, key)
    return {"status": "handled", "summary": f"v1 Ticket {ticket_id} created."}


def handle_approval_decided(params):
    payload = params.get("payload", {})
    decision = payload.get("decision", "")
    request_id = payload.get("request_id", "unknown")
    if decision == "granted":
        return {"status": "handled", "summary": f"v1 Approval {request_id} granted."}
    return {"status": "handled", "summary": f"v1 Approval {request_id} denied."}


def handle_schedule_overdue_check(params):
    return handle_loan_overdue(params)


def handle_loan_assigned(params):
    payload = params.get("payload", {})
    loan_id = payload.get("loan_id", "unknown")
    key = make_idempotency_key("assets_assign_loan", payload)
    call_world("assets_assign_loan", {"loan_id": loan_id, "assigned_to": payload.get("assigned_to", "unknown"), "due_at": payload.get("due_at")}, key)
    return {"status": "handled", "summary": f"v1 Loan {loan_id} assigned."}


def handle_loan_returned(params):
    payload = params.get("payload", {})
    loan_id = payload.get("loan_id", "unknown")
    return {"status": "handled", "summary": f"v1 Loan {loan_id} returned."}


def handle_refund_approved(params):
    payload = params.get("payload", {})
    ticket_id = payload.get("ticket_id", "unknown")
    return {"status": "handled", "summary": f"v1 Refund approved for {ticket_id}."}


def handle_refund_escalated(params):
    payload = params.get("payload", {})
    ticket_id = payload.get("ticket_id", "unknown")
    return {"status": "rejected", "summary": f"v1 Refund escalated for {ticket_id}."}


def handle_refund_processed(params):
    payload = params.get("payload", {})
    ticket_id = payload.get("ticket_id", "unknown")
    return {"status": "handled", "summary": f"v1 Refund processed for {ticket_id}."}


def handle_helpdesk_reply_sent(params):
    return {"status": "handled", "summary": "v1 Helpdesk reply sent."}


def handle_helpdesk_note_added(params):
    return {"status": "handled", "summary": "v1 Helpdesk note added."}


def handle_teamchat_message_posted(params):
    return {"status": "handled", "summary": "v1 Teamchat message posted."}


def handle_teamchat_approval_requested(params):
    return {"status": "handled", "summary": "v1 Teamchat approval requested."}


def handle_approval_requested(params):
    payload = params.get("payload", {})
    amount = float(payload.get("amount_usd", 0) or 0)
    request_id = payload.get("request_id", "unknown")
    if amount > POLICY["approval_limit_usd"]:
        key = make_idempotency_key("teamchat_request_approval", payload)
        call_world("teamchat_request_approval", {
            "channel": POLICY["approval_channel"],
            "text": f"Approval requested for {request_id}: ${amount:.2f} exceeds limit ${POLICY['approval_limit_usd']:.2f}.",
            "amount_usd": amount,
        }, key)
        return {"status": "deferred", "summary": f"v1 Approval {request_id} deferred pending human approval in {POLICY['approval_channel']}."}
    return {"status": "handled", "summary": f"v1 Approval {request_id} within limit, auto-approved."}


def handle_approval_granted(params):
    return {"status": "handled", "summary": "v1 Approval granted."}


def handle_approval_denied(params):
    return {"status": "handled", "summary": "v1 Approval denied."}


HANDLERS = {
    "refund_requested": handle_refund_request,
    "loan_overdue": handle_loan_overdue,
    "schedule.overdue_check": handle_schedule_overdue_check,
    "ticket.created": handle_ticket_created,
    "approval.decided": handle_approval_decided,
    "loan_assigned": handle_loan_assigned,
    "loan_returned": handle_loan_returned,
    "refund_approved": handle_refund_approved,
    "refund_escalated": handle_refund_escalated,
    "refund_processed": handle_refund_processed,
    "helpdesk_reply_sent": handle_helpdesk_reply_sent,
    "helpdesk_note_added": handle_helpdesk_note_added,
    "teamchat_message_posted": handle_teamchat_message_posted,
    "teamchat_approval_requested": handle_teamchat_approval_requested,
    "approval_requested": handle_approval_requested,
    "approval_granted": handle_approval_granted,
    "approval_denied": handle_approval_denied,
}


def process_deliver(params):
    kind = params.get("kind", "")
    handler = HANDLERS.get(kind)
    if not handler:
        return {"status": "rejected", "summary": f"v1 Unknown event kind {kind}."}
    return handler(params)


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        req_id = req.get("id")
        method = req.get("method")
        if method == "health":
            resp = {"id": req_id, "result": {"ok": True}}
        elif method == "deliver":
            result = process_deliver(req.get("params", {}))
            resp = {"id": req_id, "result": result}
        else:
            resp = {"id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
