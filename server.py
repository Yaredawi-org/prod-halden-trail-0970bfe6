import json
import sys
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

POLICY_PARAMS = {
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

RULES = [
    {"rule_id": "R1", "title": "Refund Policy Enforcement", "description": "Every refund request must be evaluated against the current refund policy (amount limits, product categories, time windows). If the request violates any rule, it is automatically escalated to a human operator."},
    {"rule_id": "R2", "title": "Hardware Purchase Approval", "description": "Any hardware purchase request exceeding $300 must be approved in the #it-ops channel before provisioning. The request is automatically posted for approval and held pending a human response."},
    {"rule_id": "R3", "title": "Equipment Loan Duration", "description": "Standard equipment loans are limited to 14 days. The system runs a daily overdue check (using virtual_now) and flags any loan past this window in #it-ops."},
    {"rule_id": "R4", "title": "Idempotent Mutations", "description": "All mutating service calls (e.g., assigning a loan, changing status) must include an idempotency_key to guarantee exactly‑once semantics."},
    {"rule_id": "R5", "title": "Policy Update Propagation", "description": "When the refund or loan policy is changed (via config file, DB table, or API), the bot must reload the policy within one week and apply the new rules to all incoming requests."},
]

EVENT_KINDS = [
    "ticket.created", "approval.decided", "schedule.overdue_check", "refund_requested",
    "refund_approved", "refund_escalated", "refund_processed", "loan_assigned",
    "loan_overdue", "loan_returned", "approval_requested", "approval_granted",
    "approval_denied", "helpdesk_reply_sent", "helpdesk_note_added",
    "teamchat_message_posted", "teamchat_approval_requested",
]

MUTATING_SERVICES = {
    "helpdesk_reply", "helpdesk_note", "helpdesk_set_status", "assets_assign_loan",
    "teamchat_request_approval", "teamchat_post",
}

NON_MUTATING_SERVICES = {"loans_list_active"}


class PolicyStore:
    def __init__(self):
        self.params = dict(POLICY_PARAMS)
        self.rules = [dict(r) for r in RULES]
        self.last_reload = datetime.now(timezone.utc)

    def reload_if_needed(self):
        now = datetime.now(timezone.utc)
        if (now - self.last_reload) > timedelta(days=7):
            self.params = dict(POLICY_PARAMS)
            self.rules = [dict(r) for r in RULES]
            self.last_reload = now

    def get_param(self, key: str, default: Any = None) -> Any:
        return self.params.get(key, default)


class IdempotencyStore:
    def __init__(self):
        self.seen_keys: Dict[str, Dict[str, Any]] = {}

    def check(self, key: str) -> Optional[Dict[str, Any]]:
        return self.seen_keys.get(key)

    def record(self, key: str, result: Dict[str, Any]):
        self.seen_keys[key] = result


policy_store = PolicyStore()
idempotency_store = IdempotencyStore()


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def format_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_idempotency_key(kind: str, payload: Dict[str, Any]) -> str:
    parts = [kind]
    for k in sorted(payload.keys()):
        parts.append(f"{k}={payload[k]}")
    return "|".join(parts) + f"|{uuid.uuid4().hex[:8]}"


def evaluate_refund(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    amount = payload.get("amount_usd", 0)
    category = payload.get("category", "")
    requested_at = payload.get("requested_at")
    reason = payload.get("reason", "")

    violations = []

    amount_limit = policy_store.get_param("refund_amount_limit_usd")
    if amount_limit is not None and amount > amount_limit:
        violations.append(f"amount {amount} exceeds limit {amount_limit}")

    excluded = policy_store.get_param("refund_product_categories_excluded", [])
    if category in excluded:
        violations.append(f"category {category} is excluded")

    window_days = policy_store.get_param("refund_time_window_days")
    if window_days is not None and requested_at:
        req_time = parse_iso(requested_at)
        if (virtual_now - req_time).days > window_days:
            violations.append(f"request older than {window_days} days")

    return {
        "allowed": len(violations) == 0,
        "violations": violations,
        "reason": reason,
        "amount_usd": amount,
        "category": category,
    }


def handle_refund_requested(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    evaluation = evaluate_refund(payload, virtual_now)
    if evaluation["allowed"]:
        return {
            "status": "handled",
            "summary": f"Refund of ${evaluation['amount_usd']} for {evaluation['category']} approved per policy.",
            "evaluation": evaluation,
        }
    else:
        return {
            "status": "escalated",
            "summary": f"Refund escalated: {', '.join(evaluation['violations'])}.",
            "evaluation": evaluation,
            "escalation_channel": policy_store.get_param("escalation_channels", ["#it-ops"])[0],
        }


def handle_loan_assigned(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    loan_id = payload.get("loan_id", "unknown")
    duration_days = payload.get("duration_days", policy_store.get_param("loan_max_duration_days", 14))
    due_date = virtual_now + timedelta(days=duration_days)
    return {
        "status": "handled",
        "summary": f"Loan {loan_id} assigned, due {format_iso(due_date)}.",
        "loan_id": loan_id,
        "due_date": format_iso(due_date),
    }


def handle_overdue_check(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    active_loans = payload.get("active_loans", [])
    max_days = policy_store.get_param("loan_max_duration_days", 14)
    overdue = []
    for loan in active_loans:
        assigned_at = parse_iso(loan.get("assigned_at", virtual_now.isoformat()))
        if (virtual_now - assigned_at).days > max_days:
            overdue.append({
                "loan_id": loan.get("loan_id", "unknown"),
                "assigned_at": loan.get("assigned_at"),
                "days_overdue": (virtual_now - assigned_at).days - max_days,
            })
    if overdue:
        return {
            "status": "handled",
            "summary": f"{len(overdue)} loan(s) overdue, flagged in {policy_store.get_param('approval_channel', '#it-ops')}.",
            "overdue_loans": overdue,
            "channel": policy_store.get_param("approval_channel", "#it-ops"),
        }
    return {
        "status": "handled",
        "summary": "No overdue loans.",
        "overdue_loans": [],
    }


def handle_hardware_approval(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    amount = payload.get("amount_usd", 0)
    limit = policy_store.get_param("hardware_approval_amount_usd", 300)
    if amount > limit:
        return {
            "status": "deferred",
            "summary": f"Hardware purchase ${amount} exceeds ${limit}, awaiting approval in {policy_store.get_param('approval_channel', '#it-ops')}.",
            "amount_usd": amount,
            "limit_usd": limit,
            "channel": policy_store.get_param("approval_channel", "#it-ops"),
        }
    return {
        "status": "handled",
        "summary": f"Hardware purchase ${amount} within limit, auto-approved.",
    }


def dispatch(kind: str, payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    if kind == "refund_requested":
        return handle_refund_requested(payload, virtual_now)
    if kind == "loan_assigned":
        return handle_loan_assigned(payload, virtual_now)
    if kind == "schedule.overdue_check":
        return handle_overdue_check(payload, virtual_now)
    if kind == "approval_requested" or kind == "hardware_purchase":
        return handle_hardware_approval(payload, virtual_now)
    return {
        "status": "handled",
        "summary": f"Event {kind} received and logged.",
    }


def process_request(req: Dict[str, Any]) -> Dict[str, Any]:
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params", {})

    if method == "health":
        return {"id": req_id, "result": {"ok": True}}

    if method == "deliver":
        kind = params.get("kind", "")
        virtual_now_str = params.get("virtual_now", policy_store.get_param("virtual_now"))
        payload = params.get("payload", {})

        try:
            virtual_now = parse_iso(virtual_now_str)
        except Exception:
            virtual_now = parse_iso(policy_store.get_param("virtual_now"))

        policy_store.reload_if_needed()

        if kind in MUTATING_SERVICES or kind in {"refund_requested", "loan_assigned", "approval_requested"}:
            idempotency_key = params.get("idempotency_key") or make_idempotency_key(kind, payload)
            cached = idempotency_store.check(idempotency_key)
            if cached is not None:
                return {"id": req_id, "result": cached}

        result = dispatch(kind, payload, virtual_now)

        response = {
            "id": req_id,
            "result": {
                "status": result.get("status", "handled"),
                "summary": result.get("summary", ""),
            },
        }

        if kind in MUTATING_SERVICES:
            response["result"]["idempotency_key"] = idempotency_key

        if result.get("status") == "escalated":
            response["result"]["escalation_channel"] = result.get("escalation_channel")
            response["result"]["violations"] = result.get("evaluation", {}).get("violations", [])

        if result.get("status") == "deferred":
            response["result"]["channel"] = result.get("channel")

        idempotency_store.record(idempotency_key, response["result"])
        return response

    return {"id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main():
    for line in sys.stdin:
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
