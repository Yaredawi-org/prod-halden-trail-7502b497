import sys
import json
import os
import hashlib
from pathlib import Path
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

STATE: Dict[str, Any] = {
    "processed_events": [],
    "pending_approvals": {},
    "completed_actions": []
}

def load_mold() -> Dict[str, Any]:
    mold_path = Path(__file__).resolve().parent / "mold.json"
    with open(mold_path, "r", encoding="utf-8") as f:
        return json.load(f)

MOLD = load_mold()
VERSION = MOLD.get("version", "v1")
POLICY = MOLD.get("policy_params", {})
SERVICES = {s["name"]: s for s in MOLD.get("services", [])}
EVENT_KINDS = set(MOLD.get("event_kinds", []))
RULES = {r["rule_id"]: r for r in MOLD.get("rules", [])}

def load_state() -> None:
    global STATE
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    if state_path and Path(state_path).exists():
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                STATE = json.load(f)
        except Exception:
            pass

def save_state() -> None:
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    if state_path:
        tmp = state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(STATE, f)
        os.replace(tmp, state_path)

def parse_virtual_now(virtual_now: str) -> datetime:
    try:
        return datetime.fromisoformat(virtual_now.replace("Z", "+00:00"))
    except Exception:
        return datetime.fromisoformat("2026-12-15T11:00:00+00:00")

def make_idempotency_key(*parts: str) -> str:
    data = "|".join(parts)
    return hashlib.sha256(data.encode()).hexdigest()[:32]

def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str] = None) -> Dict[str, Any]:
    if tool_name not in SERVICES:
        return {"error": f"Tool {tool_name} not in services"}
    cid = make_idempotency_key("call", tool_name, json.dumps(arguments, sort_keys=True))
    msg = {
        "id": cid,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key or cid
        }
    }
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {"error": "No response from world"}
    try:
        resp = json.loads(line)
        if "error" in resp:
            return {"error": resp["error"]}
        return resp.get("result", {})
    except Exception as e:
        return {"error": str(e)}

def handle_ticket_created(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    ticket_id = payload.get("ticket_id")
    message = payload.get("message", "")
    if not ticket_id:
        return {"status": "rejected", "summary": "Missing ticket_id (R1) under " + VERSION}
    event_key = f"ticket_created:{ticket_id}"
    if event_key in STATE["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate ticket {ticket_id} ignored (R1, R4) under " + VERSION}
    STATE["processed_events"].append(event_key)
    save_state()
    world_call("helpdesk_note", {"ticket_id": ticket_id, "note": f"Refund request received: {message}"})
    world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "pending_review"})
    return {"status": "handled", "summary": f"Ticket {ticket_id} created and noted (R1) under " + VERSION}

def handle_refund_requested(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    ticket_id = payload.get("ticket_id")
    amount = payload.get("amount_usd")
    category = payload.get("product_category", "")
    purchase_date_str = payload.get("purchase_date")
    if not ticket_id or amount is None:
        return {"status": "rejected", "summary": "Missing ticket_id or amount (R1) under " + VERSION}
    event_key = f"refund_requested:{ticket_id}:{amount}"
    if event_key in STATE["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate refund request for {ticket_id} ignored (R1, R4) under " + VERSION}
    STATE["processed_events"].append(event_key)
    save_state()
    
    excluded = POLICY.get("refund_product_categories_excluded", [])
    if category in excluded:
        world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Refund denied: category '{category}' is excluded from refunds." + POLICY.get("reply_signature", "")})
        world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "denied"})
        return {"status": "handled", "summary": f"Refund for {ticket_id} denied - excluded category (R1) under " + VERSION}
    
    try:
        purchase_date = datetime.fromisoformat(purchase_date_str.replace("Z", "+00:00")) if purchase_date_str else virtual_now
    except Exception:
        purchase_date = virtual_now
    
    days_diff = (virtual_now - purchase_date).days
    window_days = POLICY.get("window_days", 14)
    late_window = POLICY.get("late_window_days", 60)
    defect_window = POLICY.get("defect_window_days", 365)
    
    if days_diff > defect_window:
        world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Refund denied: purchase too old ({days_diff} days > {defect_window})." + POLICY.get("reply_signature", "")})
        world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "denied"})
        return {"status": "handled", "summary": f"Refund for {ticket_id} denied - outside defect window (R1) under " + VERSION}
    
    approval_limit = POLICY.get("approval_limit_usd", 300.0)
    if amount > approval_limit:
        approval_key = make_idempotency_key("refund_approval", ticket_id, str(amount))
        result = world_call("teamchat_request_approval", {
            "channel": POLICY.get("approval_channel", "#it-ops"),
            "message": f"Refund approval needed: Ticket {ticket_id}, Amount ${amount:.2f}, Category {category}, Days since purchase {days_diff}",
            "approval_id": approval_key
        }, idempotency_key=approval_key)
        if "error" not in result:
            approval_id = result.get("approval_id", approval_key)
            STATE["pending_approvals"][approval_id] = {
                "type": "refund",
                "ticket_id": ticket_id,
                "amount": amount,
                "category": category,
                "purchase_date": purchase_date_str
            }
            save_state()
            return {"status": "deferred", "summary": f"Refund {ticket_id} ${amount:.2f} pending approval {approval_id} (R1) under " + VERSION}
    
    world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Refund approved: ${amount:.2f} will be processed." + POLICY.get("reply_signature", "")})
    world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "approved"})
    return {"status": "handled", "summary": f"Refund {ticket_id} ${amount:.2f} auto-approved (R1) under " + VERSION}

def handle_approval_decided(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    approval_id = payload.get("approval_id")
    decision = payload.get("decision", "").lower()
    event_id = payload.get("event_id", approval_id)
    if not approval_id:
        return {"status": "rejected", "summary": "Missing approval_id (R2) under " + VERSION}
    dedup_key = f"approval_decided:{event_id}:{decision}"
    if dedup_key in STATE["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate approval decision ignored (R4) under " + VERSION}
    STATE["processed_events"].append(dedup_key)
    
    pending = STATE["pending_approvals"].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"No pending action for approval {approval_id} (R2) under " + VERSION}
    
    save_state()
    
    if decision == "approved":
        if pending["type"] == "refund":
            world_call("helpdesk_reply", {"ticket_id": pending["ticket_id"], "message": f"Refund approved: ${pending['amount']:.2f} will be processed." + POLICY.get("reply_signature", "")})
            world_call("helpdesk_set_status", {"ticket_id": pending["ticket_id"], "status": "approved"})
            return {"status": "handled", "summary": f"Refund {pending['ticket_id']} approved via {approval_id} (R1, R2) under " + VERSION}
        elif pending["type"] == "hardware":
            world_call("teamchat_post", {"channel": POLICY.get("approval_channel", "#it-ops"), "message": f"Hardware purchase approved: {pending.get('item', 'item')} for ${pending.get('amount', 0):.2f}"})
            return {"status": "handled", "summary": f"Hardware purchase approved via {approval_id} (R2) under " + VERSION}
    else:
        if pending["type"] == "refund":
            world_call("helpdesk_reply", {"ticket_id": pending["ticket_id"], "message": f"Refund request denied." + POLICY.get("reply_signature", "")})
            world_call("helpdesk_set_status", {"ticket_id": pending["ticket_id"], "status": "denied"})
            return {"status": "handled", "summary": f"Refund {pending['ticket_id']} denied via {approval_id} (R1, R2) under " + VERSION}
        elif pending["type"] == "hardware":
            world_call("teamchat_post", {"channel": POLICY.get("approval_channel", "#it-ops"), "message": f"Hardware purchase denied: {pending.get('item', 'item')}"})
            return {"status": "handled", "summary": f"Hardware purchase denied via {approval_id} (R2) under " + VERSION}
    
    return {"status": "handled", "summary": f"Approval {approval_id} processed (R2) under " + VERSION}

def handle_schedule_overdue_check(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    result = world_call("loans_list_active", {})
    if "error" in result:
        return {"status": "handled", "summary": f"Overdue check: failed to list loans (R3) under " + VERSION}
    
    loans = result.get("loans", [])
    max_duration = POLICY.get("loan_max_duration_days", 14)
    overdue_count = 0
    
    for loan in loans:
        loan_id = loan.get("loan_id")
        start_date_str = loan.get("start_date")
        if not loan_id or not start_date_str:
            continue
        try:
            start_date = datetime.fromisoformat(start_date_str.replace("Z", "+00:00"))
        except Exception:
            continue
        days_out = (virtual_now - start_date).days
        if days_out > max_duration:
            overdue_count += 1
            world_call("teamchat_post", {
                "channel": POLICY.get("approval_channel", "#it-ops"),
                "message": f"OVERDUE LOAN: {loan_id} checked out {days_out} days ago (max {max_duration} days). Asset: {loan.get('asset_id', 'unknown')}, User: {loan.get('user_id', 'unknown')}"
            })
            world_call("helpdesk_note", {"ticket_id": f"loan-{loan_id}", "note": f"Loan {loan_id} flagged as overdue ({days_out} days)"})
    
    save_state()
    return {"status": "handled", "summary": f"Overdue check: {overdue_count} overdue loans flagged (R3) under " + VERSION}

def handle_loan_assigned(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    loan_id = payload.get("loan_id")
    asset_id = payload.get("asset_id")
    user_id = payload.get("user_id")
    if not loan_id or not asset_id or not user_id:
        return {"status": "rejected", "summary": "Missing loan_id, asset_id, or user_id (R3) under " + VERSION}
    event_key = f"loan_assigned:{loan_id}"
    if event_key in STATE["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate loan assignment ignored (R4) under " + VERSION}
    STATE["processed_events"].append(event_key)
    
    idempotency_key = make_idempotency_key("assign_loan", loan_id, asset_id, user_id)
    world_call("assets_assign_loan", {"loan_id": loan_id, "asset_id": asset_id, "user_id": user_id}, idempotency_key=idempotency_key)
    world_call("teamchat_post", {"channel": POLICY.get("approval_channel", "#it-ops"), "message": f"Loan assigned: {loan_id} - Asset {asset_id} to User {user_id}"})
    save_state()
    return {"status": "handled", "summary": f"Loan {loan_id} assigned (R3, R4) under " + VERSION}

def handle_refund_approved(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    ticket_id = payload.get("ticket_id")
    amount = payload.get("amount_usd")
    if not ticket_id or amount is None:
        return {"status": "rejected", "summary": "Missing ticket_id or amount (R1) under " + VERSION}
    event_key = f"refund_approved:{ticket_id}:{amount}"
    if event_key in STATE["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate refund approval ignored (R4) under " + VERSION}
    STATE["processed_events"].append(event_key)
    world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Refund of ${amount:.2f} has been approved and is being processed." + POLICY.get("reply_signature", "")})
    world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "processing"})
    save_state()
    return {"status": "handled", "summary": f"Refund {ticket_id} ${amount:.2f} approved (R1) under " + VERSION}

def handle_refund_processed(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    ticket_id = payload.get("ticket_id")
    amount = payload.get("amount_usd")
    if not ticket_id or amount is None:
        return {"status": "rejected", "summary": "Missing ticket_id or amount (R1) under " + VERSION}
    event_key = f"refund_processed:{ticket_id}:{amount}"
    if event_key in STATE["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate refund processed ignored (R4) under " + VERSION}
    STATE["processed_events"].append(event_key)
    world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Refund of ${amount:.2f} has been completed." + POLICY.get("reply_signature", "")})
    world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "completed"})
    save_state()
    return {"status": "handled", "summary": f"Refund {ticket_id} ${amount:.2f} processed (R1) under " + VERSION}

def handle_loan_overdue(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    loan_id = payload.get("loan_id")
    days_overdue = payload.get("days_overdue", 0)
    if not loan_id:
        return {"status": "rejected", "summary": "Missing loan_id (R3) under " + VERSION}
    event_key = f"loan_overdue:{loan_id}"
    if event_key in STATE["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate loan overdue ignored (R4) under " + VERSION}
    STATE["processed_events"].append(event_key)
    world_call("teamchat_post", {"channel": POLICY.get("approval_channel", "#it-ops"), "message": f"Loan {loan_id} is {days_overdue} days overdue (max {POLICY.get('loan_max_duration_days', 14)} days)"})
    save_state()
    return {"status": "handled", "summary": f"Loan {loan_id} overdue notification sent (R3) under " + VERSION}

def handle_loan_returned(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    loan_id = payload.get("loan_id")
    if not loan_id:
        return {"status": "rejected", "summary": "Missing loan_id (R3) under " + VERSION}
    event_key = f"loan_returned:{loan_id}"
    if event_key in STATE["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate loan return ignored (R4) under " + VERSION}
    STATE["processed_events"].append(event_key)
    world_call("teamchat_post", {"channel": POLICY.get("approval_channel", "#it-ops"), "message": f"Loan {loan_id} has been returned"})
    save_state()
    return {"status": "handled", "summary": f"Loan {loan_id} returned (R3) under " + VERSION}

def handle_approval_requested(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    approval_id = payload.get("approval_id")
    item = payload.get("item", "hardware")
    amount = payload.get("amount_usd", 0)
    if not approval_id:
        return {"status": "rejected", "summary": "Missing approval_id (R2) under " + VERSION}
    event_key = f"approval_requested:{approval_id}"
    if event_key in STATE["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate approval request ignored (R4) under " + VERSION}
    STATE["processed_events"].append(event_key)
    
    hardware_limit = POLICY.get("hardware_approval_amount_usd", 300)
    if amount > hardware_limit:
        result = world_call("teamchat_request_approval", {
            "channel": POLICY.get("approval_channel", "#it-ops"),
            "message": f"Hardware purchase approval needed: {item} for ${amount:.2f}",
            "approval_id": approval_id
        }, idempotency_key=make_idempotency_key("hw_approval", approval_id, str(amount)))
        if "error" not in result:
            STATE["pending_approvals"][approval_id] = {"type": "hardware", "item": item, "amount": amount}
            save_state()
            return {"status": "deferred", "summary": f"Hardware {item} ${amount:.2f} pending approval {approval_id} (R2) under " + VERSION}
    
    world_call("teamchat_post", {"channel": POLICY.get("approval_channel", "#it-ops"), "message": f"Hardware purchase auto-approved: {item} for ${amount:.2f}"})
    save_state()
    return {"status": "handled", "summary": f"Hardware {item} ${amount:.2f} auto-approved (R2) under " + VERSION}

def handle_helpdesk_reply_sent(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    ticket_id = payload.get("ticket_id")
    if not ticket_id:
        return {"status": "rejected", "summary": "Missing ticket_id"}
    event_key = f"helpdesk_reply_sent:{ticket_id}"
    if event_key in STATE["processed_events"]:
        return {"status": "handled", "summary": "Duplicate reply ignored (R4)"}
    STATE["processed_events"].append(event_key)
    save_state()
    return {"status": "handled", "summary": f"Reply sent for {ticket_id} logged"}

def handle_helpdesk_note_added(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    ticket_id = payload.get("ticket_id")
    if not ticket_id:
        return {"status": "rejected", "summary": "Missing ticket_id"}
    event_key = f"helpdesk_note_added:{ticket_id}"
    if event_key in STATE["processed_events"]:
        return {"status": "handled", "summary": "Duplicate note ignored (R4)"}
    STATE["processed_events"].append(event_key)
    save_state()
    return {"status": "handled", "summary": f"Note added for {ticket_id} logged"}

def handle_teamchat_message_posted(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    channel = payload.get("channel", "")
    message = payload.get("message", "")
    event_key = f"teamchat_message_posted:{channel}:{hashlib.md5(message.encode()).hexdigest()[:8]}"
    if event_key in STATE["processed_events"]:
        return {"status": "handled", "summary": "Duplicate teamchat message ignored (R4)"}
    STATE["processed_events"].append(event_key)
    save_state()
    return {"status": "handled", "summary": f"Teamchat message posted to {channel} logged"}

def handle_teamchat_approval_requested(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    approval_id = payload.get("approval_id")
    if not approval_id:
        return {"status": "rejected", "summary": "Missing approval_id"}
    event_key = f"teamchat_approval_requested:{approval_id}"
    if event_key in STATE["processed_events"]:
        return {"status": "handled", "summary": "Duplicate approval request ignored (R4)"}
    STATE["processed_events"].append(event_key)
    save_state()
    return {"status": "handled", "summary": f"Teamchat approval {approval_id} requested logged"}

def handle_refund_escalated(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    ticket_id = payload.get("ticket_id")
    reason = payload.get("reason", "Policy violation")
    if not ticket_id:
        return {"status": "rejected", "summary": "Missing ticket_id (R1) under " + VERSION}
    event_key = f"refund_escalated:{ticket_id}"
    if event_key in STATE["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate escalation ignored (R4) under " + VERSION}
    STATE["processed_events"].append(event_key)
    for ch in POLICY.get("escalation_channels", ["#it-ops"]):
        world_call("teamchat_post", {"channel": ch, "message": f"ESCALATED REFUND: {ticket_id} - {reason}"})
    world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "escalated"})
    save_state()
    return {"status": "handled", "summary": f"Refund {ticket_id} escalated (R1) under " + VERSION}

def handle_approval_granted(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    return handle_approval_decided({**payload, "decision": "approved"}, virtual_now)

def handle_approval_denied(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    return handle_approval_decided({**payload, "decision": "denied"}, virtual_now)

def handle_deliver(msg: Dict[str, Any]) -> Dict[str, Any]:
    req_id = msg.get("id")
    params = msg.get("params") or {}
    kind = params.get("kind", "")
    virtual_now_str = params.get("virtual_now", "")
    payload = params.get("payload") or {}
    
    if kind not in EVENT_KINDS:
        return {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown kind {kind} under " + VERSION}}
    
    load_state()
    virtual_now = parse_virtual_now(virtual_now_str)
    
    try:
        if kind == "ticket.created":
            result = handle_ticket_created(payload, virtual_now)
        elif kind == "refund_requested":
            result = handle_refund_requested(payload, virtual_now)
        elif kind == "approval.decided":
            result = handle_approval_decided(payload, virtual_now)
        elif kind == "schedule.overdue_check":
            result = handle_schedule_overdue_check(payload, virtual_now)
        elif kind == "loan_assigned":
            result = handle_loan_assigned(payload, virtual_now)
        elif kind == "refund_approved":
            result = handle_refund_approved(payload, virtual_now)
        elif kind == "refund_processed":
            result = handle_refund_processed(payload, virtual_now)
        elif kind == "loan_overdue":
            result = handle_loan_overdue(payload, virtual_now)
        elif kind == "loan_returned":
            result = handle_loan_returned(payload, virtual_now)
        elif kind == "approval_requested":
            result = handle_approval_requested(payload, virtual_now)
        elif kind == "refund_escalated":
            result = handle_refund_escalated(payload, virtual_now)
        elif kind == "approval_granted":
            result = handle_approval_granted(payload, virtual_now)
        elif kind == "approval_denied":
            result = handle_approval_denied(payload, virtual_now)
        elif kind == "helpdesk_reply_sent":
            result = handle_helpdesk_reply_sent(payload, virtual_now)
        elif kind == "helpdesk_note_added":
            result = handle_helpdesk_note_added(payload, virtual_now)
        elif kind == "teamchat_message_posted":
            result = handle_teamchat_message_posted(payload, virtual_now)
        elif kind == "teamchat_approval_requested":
            result = handle_teamchat_approval_requested(payload, virtual_now)
        else:
            result = {"status": "rejected", "summary": f"Unhandled kind {kind} under " + VERSION}
    except Exception as e:
        result = {"status": "rejected", "summary": f"Error handling {kind}: {e} under " + VERSION}
    
    save_state()
    return {"id": req_id, "result": result}

def handle_health(msg: Dict[str, Any]) -> Dict[str, Any]:
    req_id = msg.get("id")
    return {"id": req_id, "result": {"ok": True, "version": VERSION}}

def main() -> None:
    load_state()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        method = msg.get("method", "")
        if method == "health":
            resp = handle_health(msg)
        elif method == "deliver":
            resp = handle_deliver(msg)
        else:
            resp = {"id": msg.get("id"), "result": {"status": "rejected", "summary": f"Unknown method {method} under " + VERSION}}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
