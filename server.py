import json
import sys
import uuid
from datetime import datetime, timezone, timedelta

PRODUCT_ID = "prod-halden-trail-0970bfe6"
VERSION = "v1"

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

idempotency_store = {}


def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def now_utc():
    return datetime.now(timezone.utc)


def make_idempotency_key(kind, payload):
    raw = f"{kind}:{json.dumps(payload, sort_keys=True)}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, raw))


def call_world_tool(tool_name, arguments, idempotency_key):
    if tool_name not in ALLOWED_TOOLS:
        return {"error": f"tool {tool_name} not allowed"}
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
        return {"error": "no response from world"}
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return {"error": "invalid response from world"}


def evaluate_refund(payload):
    amount = float(payload.get("amount_usd", 0) or 0)
    category = (payload.get("category") or "").lower()
    requested_at = parse_iso(payload.get("requested_at"))
    virtual_now = parse_iso(POLICY.get("virtual_now")) or now_utc()

    limit = POLICY.get("refund_amount_limit_usd")
    if limit is not None and amount > float(limit):
        return False, f"amount ${amount:.2f} exceeds limit ${float(limit):.2f}"

    excluded = POLICY.get("refund_product_categories_excluded") or []
    if category in [c.lower() for c in excluded]:
        return False, f"category {category} is excluded"

    window_days = POLICY.get("refund_time_window_days")
    if window_days is not None and requested_at is not None:
        if virtual_now - requested_at > timedelta(days=int(window_days)):
            return False, f"request outside {window_days}-day window"

    return True, "approved per policy"


def handle_refund_requested(req_id, payload):
    idempotency_key = make_idempotency_key("refund_requested", payload)

    if POLICY.get("idempotency_required") and idempotency_key in idempotency_store:
        return {"id": req_id, "result": {"status": "handled", "summary": f"v1 duplicate refund request {idempotency_key} already processed"}}

    ok, reason = evaluate_refund(payload)
    amount = float(payload.get("amount_usd", 0) or 0)
    category = payload.get("category", "unknown")

    if not ok:
        note_args = {"ticket_id": payload.get("ticket_id", "unknown"), "content": f"Refund of ${amount:.2f} for {category} rejected: {reason}"}
        call_world_tool("helpdesk_note", note_args, idempotency_key)
        reply_args = {"ticket_id": payload.get("ticket_id", "unknown"), "content": f"Your refund request for ${amount:.2f} ({category}) could not be approved: {reason}.\n{POLICY['reply_signature']}"}
        call_world_tool("helpdesk_reply", reply_args, idempotency_key)
        status_args = {"ticket_id": payload.get("ticket_id", "unknown"), "status": "rejected"}
        call_world_tool("helpdesk_set_status", status_args, idempotency_key)
        idempotency_store[idempotency_key] = {"status": "rejected", "summary": f"v1 Refund of ${amount:.2f} for {category} rejected: {reason}"}
        return {"id": req_id, "result": {"status": "rejected", "summary": f"v1 Refund of ${amount:.2f} for {category} rejected: {reason}"}}

    # Approved: post for approval if over limit, otherwise process directly
    approval_limit = POLICY.get("approval_limit_usd", 300.0)
    if amount > approval_limit:
        teamchat_args = {
            "channel": POLICY["approval_channel"],
            "message": f"Refund approval requested: ${amount:.2f} for {category} (ticket {payload.get('ticket_id', 'unknown')}). Reply approve/deny.",
        }
        call_world_tool("teamchat_request_approval", teamchat_args, idempotency_key)
        idempotency_store[idempotency_key] = {"status": "deferred", "summary": f"v1 Refund of ${amount:.2f} for {category} pending approval (over ${approval_limit:.2f})"}
        return {"id": req_id, "result": {"status": "deferred", "summary": f"v1 Refund of ${amount:.2f} for {category} pending approval"}}

    note_args = {"ticket_id": payload.get("ticket_id", "unknown"), "content": f"Refund of ${amount:.2f} for {category} approved per policy."}
    call_world_tool("helpdesk_note", note_args, idempotency_key)
    reply_args = {"ticket_id": payload.get("ticket_id", "unknown"), "content": f"Your refund of ${amount:.2f} for {category} has been approved.\n{POLICY['reply_signature']}"}
    call_world_tool("helpdesk_reply", reply_args, idempotency_key)
    status_args = {"ticket_id": payload.get("ticket_id", "unknown"), "status": "refund_approved"}
    call_world_tool("helpdesk_set_status", status_args, idempotency_key)
    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Refund of ${amount:.2f} for {category} approved per policy."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Refund of ${amount:.2f} for {category} approved per policy."}}


def handle_approval_decided(req_id, payload):
    idempotency_key = make_idempotency_key("approval.decided", payload)
    decision = payload.get("decision", "").lower()
    ticket_id = payload.get("ticket_id", "unknown")
    amount = float(payload.get("amount_usd", 0) or 0)
    category = payload.get("category", "unknown")

    if decision == "approved":
        note_args = {"ticket_id": ticket_id, "content": f"Refund of ${amount:.2f} for {category} approved by human operator."}
        call_world_tool("helpdesk_note", note_args, idempotency_key)
        reply_args = {"ticket_id": ticket_id, "content": f"Your refund of ${amount:.2f} for {category} has been approved.\n{POLICY['reply_signature']}"}
        call_world_tool("helpdesk_reply", reply_args, idempotency_key)
        status_args = {"ticket_id": ticket_id, "status": "refund_approved"}
        call_world_tool("helpdesk_set_status", status_args, idempotency_key)
        idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Refund of ${amount:.2f} for {category} approved by operator."}
        return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Refund of ${amount:.2f} for {category} approved by operator."}}
    else:
        note_args = {"ticket_id": ticket_id, "content": f"Refund of ${amount:.2f} for {category} denied by human operator."}
        call_world_tool("helpdesk_note", note_args, idempotency_key)
        reply_args = {"ticket_id": ticket_id, "content": f"Your refund request for ${amount:.2f} ({category}) was denied.\n{POLICY['reply_signature']}"}
        call_world_tool("helpdesk_reply", reply_args, idempotency_key)
        status_args = {"ticket_id": ticket_id, "status": "refund_denied"}
        call_world_tool("helpdesk_set_status", status_args, idempotency_key)
        idempotency_store[idempotency_key] = {"status": "rejected", "summary": f"v1 Refund of ${amount:.2f} for {category} denied by operator."}
        return {"id": req_id, "result": {"status": "rejected", "summary": f"v1 Refund of ${amount:.2f} for {category} denied by operator."}}


def handle_schedule_overdue_check(req_id, payload):
    virtual_now = parse_iso(POLICY.get("virtual_now")) or now_utc()
    max_days = POLICY.get("loan_max_duration_days", 14)

    list_args = {}
    list_response = call_world_tool("loans_list_active", list_args, make_idempotency_key("loans_list_active", list_args))

    loans = []
    if isinstance(list_response, dict) and "result" in list_response:
        res = list_response["result"]
        if isinstance(res, dict):
            loans = res.get("loans", [])
        elif isinstance(res, list):
            loans = res

    flagged = []
    for loan in loans:
        due_at = parse_iso(loan.get("due_at") or loan.get("returned_at"))
        if due_at and virtual_now - due_at > timedelta(days=max_days):
            flagged.append(loan)
            assign_args = {"loan_id": loan.get("loan_id", "unknown"), "asset_id": loan.get("asset_id", "unknown"), "user_id": loan.get("user_id", "unknown")}
            call_world_tool("assets_assign_loan", assign_args, make_idempotency_key("assets_assign_loan", assign_args))

    if flagged:
        msg = f"Overdue equipment loans detected ({len(flagged)}): " + ", ".join([l.get("loan_id", "unknown") for l in flagged])
        teamchat_args = {"channel": POLICY["approval_channel"], "message": msg}
        call_world_tool("teamchat_post", teamchat_args, make_idempotency_key("teamchat_post", teamchat_args))
        summary = f"v1 Overdue check: {len(flagged)} loan(s) past {max_days}-day limit flagged in {POLICY['approval_channel']}"
        return {"id": req_id, "result": {"status": "handled", "summary": summary}}

    summary = f"v1 Overdue check: no loans past {max_days}-day limit"
    return {"id": req_id, "result": {"status": "handled", "summary": summary}}


def handle_loan_assigned(req_id, payload):
    idempotency_key = make_idempotency_key("loan_assigned", payload)
    loan_id = payload.get("loan_id", "unknown")
    due_at = parse_iso(payload.get("due_at"))
    virtual_now = parse_iso(POLICY.get("virtual_now")) or now_utc()
    max_days = POLICY.get("loan_max_duration_days", 14)

    if due_at and virtual_now - due_at > timedelta(days=max_days):
        teamchat_args = {"channel": POLICY["approval_channel"], "message": f"Loan {loan_id} assigned but already overdue."}
        call_world_tool("teamchat_post", teamchat_args, idempotency_key)
        idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Loan {loan_id} assigned and flagged overdue."}
        return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Loan {loan_id} assigned and flagged overdue."}}

    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Loan {loan_id} assigned within policy."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Loan {loan_id} assigned within policy."}}


def handle_loan_overdue(req_id, payload):
    idempotency_key = make_idempotency_key("loan_overdue", payload)
    loan_id = payload.get("loan_id", "unknown")
    teamchat_args = {"channel": POLICY["approval_channel"], "message": f"Loan {loan_id} is overdue."}
    call_world_tool("teamchat_post", teamchat_args, idempotency_key)
    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Loan {loan_id} overdue notice posted."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Loan {loan_id} overdue notice posted."}}


def handle_loan_returned(req_id, payload):
    idempotency_key = make_idempotency_key("loan_returned", payload)
    loan_id = payload.get("loan_id", "unknown")
    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Loan {loan_id} returned."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Loan {loan_id} returned."}}


def handle_ticket_created(req_id, payload):
    idempotency_key = make_idempotency_key("ticket.created", payload)
    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Ticket {payload.get('ticket_id', 'unknown')} created."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Ticket {payload.get('ticket_id', 'unknown')} created."}}


def handle_refund_approved(req_id, payload):
    idempotency_key = make_idempotency_key("refund_approved", payload)
    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Refund {payload.get('refund_id', 'unknown')} approved."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Refund {payload.get('refund_id', 'unknown')} approved."}}


def handle_refund_escalated(req_id, payload):
    idempotency_key = make_idempotency_key("refund_escalated", payload)
    refund_id = payload.get("refund_id", "unknown")
    channel = POLICY["escalation_channels"][0] if POLICY.get("escalation_channels") else POLICY["approval_channel"]
    teamchat_args = {"channel": channel, "message": f"Refund {refund_id} escalated to human operator."}
    call_world_tool("teamchat_post", teamchat_args, idempotency_key)
    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Refund {refund_id} escalated."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Refund {refund_id} escalated."}}


def handle_refund_processed(req_id, payload):
    idempotency_key = make_idempotency_key("refund_processed", payload)
    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Refund {payload.get('refund_id', 'unknown')} processed."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Refund {payload.get('refund_id', 'unknown')} processed."}}


def handle_helpdesk_reply_sent(req_id, payload):
    idempotency_key = make_idempotency_key("helpdesk_reply_sent", payload)
    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Helpdesk reply sent for {payload.get('ticket_id', 'unknown')}."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Helpdesk reply sent."}}


def handle_helpdesk_note_added(req_id, payload):
    idempotency_key = make_idempotency_key("helpdesk_note_added", payload)
    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Helpdesk note added for {payload.get('ticket_id', 'unknown')}."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Helpdesk note added."}}


def handle_teamchat_message_posted(req_id, payload):
    idempotency_key = make_idempotency_key("teamchat_message_posted", payload)
    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Teamchat message posted."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Teamchat message posted."}}


def handle_teamchat_approval_requested(req_id, payload):
    idempotency_key = make_idempotency_key("teamchat_approval_requested", payload)
    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Teamchat approval requested."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Teamchat approval requested."}}


def handle_approval_requested(req_id, payload):
    idempotency_key = make_idempotency_key("approval_requested", payload)
    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Approval requested for {payload.get('ticket_id', 'unknown')}."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Approval requested."}}


def handle_approval_granted(req_id, payload):
    idempotency_key = make_idempotency_key("approval_granted", payload)
    idempotency_store[idempotency_key] = {"status": "handled", "summary": f"v1 Approval granted for {payload.get('ticket_id', 'unknown')}."}
    return {"id": req_id, "result": {"status": "handled", "summary": f"v1 Approval granted."}}


def handle_approval_denied(req_id, payload):
    idempotency_key = make_idempotency_key("approval_denied", payload)
    idempotency_store[idempotency_key] = {"status": "rejected", "summary": f"v1 Approval denied for {payload.get('ticket_id', 'unknown')}."}
    return {"id": req_id, "result": {"status": "rejected", "summary": f"v1 Approval denied."}}


HANDLERS = {
    "ticket.created": handle_ticket_created,
    "refund_requested": handle_refund_requested,
    "approval.decided": handle_approval_decided,
    "schedule.overdue_check": handle_schedule_overdue_check,
    "refund_approved": handle_refund_approved,
    "refund_escalated": handle_refund_escalated,
    "refund_processed": handle_refund_processed,
    "loan_assigned": handle_loan_assigned,
    "loan_overdue": handle_loan_overdue,
    "loan_returned": handle_loan_returned,
    "approval_requested": handle_approval_requested,
    "approval_granted": handle_approval_granted,
    "approval_denied": handle_approval_denied,
    "helpdesk_reply_sent": handle_helpdesk_reply_sent,
    "helpdesk_note_added": handle_helpdesk_note_added,
    "teamchat_message_posted": handle_teamchat_message_posted,
    "teamchat_approval_requested": handle_teamchat_approval_requested,
}


def process_request(req):
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params", {}) or {}

    if method == "health":
        return {"id": req_id, "result": {"ok": True}}

    if method == "deliver":
        kind = params.get("kind", "")
        payload = params.get("payload", {}) or {}
        virtual_now = params.get("virtual_now", POLICY.get("virtual_now"))
        if virtual_now:
            POLICY["virtual_now"] = virtual_now

        handler = HANDLERS.get(kind)
        if not handler:
            return {"id": req_id, "result": {"status": "rejected", "summary": f"v1 unknown event kind {kind}"}}

        try:
            return handler(req_id, payload)
        except Exception as e:
            return {"id": req_id, "result": {"status": "rejected", "summary": f"v1 error: {str(e)}"}}

    return {"id": req_id, "error": {"code": -32601, "message": f"unknown method {method}"}}


def main():
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = process_request(req)
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
