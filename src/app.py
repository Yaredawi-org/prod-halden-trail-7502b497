import sys
import json
import os
import hashlib
import tempfile
from pathlib import Path
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional


class StateStore:
    def __init__(self, path: Optional[str]):
        self.path = Path(path) if path else None
        self.data = {"processed_events": [], "pending_approvals": {}, "completed_actions": []}
        if self.path and self.path.exists():
            try:
                self.data = json.loads(self.path.read_text())
            except Exception:
                pass
    def save(self):
        if not self.path:
            return
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.data, separators=(',', ':')))
        tmp.replace(self.path)
    def mark_processed(self, event_id: str):
        if event_id not in self.data["processed_events"]:
            self.data["processed_events"].append(event_id)
            self.save()
    def is_processed(self, event_id: str) -> bool:
        return event_id in self.data["processed_events"]
    def add_pending(self, approval_id: str, action: Dict):
        self.data["pending_approvals"][approval_id] = action
        self.save()
    def pop_pending(self, approval_id: str) -> Optional[Dict]:
        action = self.data["pending_approvals"].pop(approval_id, None)
        if action is not None:
            self.save()
        return action
    def add_completed(self, action_id: str):
        if action_id not in self.data["completed_actions"]:
            self.data["completed_actions"].append(action_id)
            self.save()
    def is_completed(self, action_id: str) -> bool:
        return action_id in self.data["completed_actions"]


class MoldApp:
    def __init__(self):
        self.mold_path = Path(__file__).resolve().parent / "mold.json"
        self.mold = json.loads(self.mold_path.read_text())
        self.version = self.mold.get("version", "v1")
        self.policy = self.mold.get("policy_params", {})
        self.rules = {r["rule_id"]: r for r in self.mold.get("rules", [])}
        self.services = {s["name"]: s for s in self.mold.get("services", [])}
        state_path = os.environ.get("RUNTIME_STATE_PATH")
        self.state = StateStore(state_path)
        self.world_id = 0
    def _next_world_id(self) -> str:
        self.world_id += 1
        return f"w{self.world_id}"
    def _idempotency_key(self, *parts: str) -> str:
        h = hashlib.sha256()
        for p in parts:
            h.update(p.encode())
        return h.hexdigest()[:32]
    def _parse_virtual_now(self, virtual_now: str) -> datetime:
        try:
            return datetime.fromisoformat(virtual_now.replace('Z', '+00:00'))
        except Exception:
            return datetime.fromisoformat(self.policy.get("virtual_now", "2026-12-15T11:00:00Z").replace('Z', '+00:00'))
    def _call_world(self, tool_name: str, arguments: Dict, idempotency_key: Optional[str] = None) -> Dict:
        if tool_name not in self.services:
            return {"error": f"unknown tool {tool_name}"}
        cid = self._next_world_id()
        msg = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments}}
        if idempotency_key:
            msg["params"]["idempotency_key"] = idempotency_key
        sys.stdout.write(json.dumps(msg, separators=(',', ':')) + "\n")
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            return {"error": "no response"}
        try:
            resp = json.loads(line)
        except Exception:
            return {"error": "invalid response"}
        if "error" in resp:
            return {"error": resp["error"]}
        return resp.get("result", {})
    def _handle_ticket_created(self, virtual_now: str, payload: Dict) -> Dict:
        ticket_id = payload.get("ticket_id")
        message = payload.get("message", "")
        if not ticket_id:
            return {"status": "rejected", "summary": "Missing ticket_id (R1) under " + self.version}
        event_id = f"ticket.created:{ticket_id}"
        if self.state.is_processed(event_id):
            return {"status": "handled", "summary": f"Duplicate ticket {ticket_id} ignored (R1,R4) under {self.version}"}
        self.state.mark_processed(event_id)
        msg_lower = message.lower()
        if "refund" in msg_lower:
            return self._handle_refund_request(virtual_now, ticket_id, payload)
        if any(kw in msg_lower for kw in ["hardware", "laptop", "monitor", "purchase"]):
            return self._handle_hardware_request(virtual_now, ticket_id, payload)
        if any(kw in msg_lower for kw in ["loan", "borrow", "equipment"]):
            return self._handle_loan_request(virtual_now, ticket_id, payload)
        return {"status": "handled", "summary": f"Ticket {ticket_id} categorized, no action (R1) under {self.version}"}
    def _handle_refund_request(self, virtual_now: str, ticket_id: str, payload: Dict) -> Dict:
        amount = payload.get("amount_usd")
        category = payload.get("product_category", "")
        purchase_date_str = payload.get("purchase_date")
        if amount is None or not purchase_date_str:
            self._call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Refund request needs amount and purchase date. {self.policy.get('reply_signature', '')}"}, self._idempotency_key("reply", ticket_id, "need_info"))
            return {"status": "handled", "summary": f"Refund request {ticket_id} missing fields (R1) under {self.version}"}
        try:
            purchase_dt = datetime.fromisoformat(purchase_date_str.replace('Z', '+00:00'))
        except Exception:
            self._call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Invalid purchase date format. {self.policy.get('reply_signature', '')}"}, self._idempotency_key("reply", ticket_id, "bad_date"))
            return {"status": "handled", "summary": f"Refund request {ticket_id} bad date (R1) under {self.version}"}
        vnow = self._parse_virtual_now(virtual_now)
        days_diff = (vnow - purchase_dt).days
        window = self.policy.get("window_days", 14)
        late_window = self.policy.get("late_window_days", 60)
        defect_window = self.policy.get("defect_window_days", 365)
        excluded = self.policy.get("refund_product_categories_excluded", [])
        limit = self.policy.get("refund_amount_limit_usd")
        escalate = False
        reason = []
        if category in excluded:
            escalate = True
            reason.append(f"category {category} excluded")
        if limit is not None and amount > limit:
            escalate = True
            reason.append(f"amount {amount} > limit {limit}")
        if days_diff > defect_window:
            escalate = True
            reason.append(f"purchase {days_diff} days ago > defect window {defect_window}")
        elif days_diff > late_window:
            escalate = True
            reason.append(f"purchase {days_diff} days ago > late window {late_window}")
        elif days_diff > window:
            escalate = True
            reason.append(f"purchase {days_diff} days ago > standard window {window}")
        if escalate:
            self._call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "escalated"}, self._idempotency_key("status", ticket_id, "escalated"))
            self._call_world("helpdesk_note", {"ticket_id": ticket_id, "note": f"Refund escalated: {'; '.join(reason)} (R1)"}, self._idempotency_key("note", ticket_id, "escalated"))
            for ch in self.policy.get("escalation_channels", ["#it-ops"]):
                self._call_world("teamchat_post", {"channel": ch, "message": f"Refund escalation for {ticket_id}: {'; '.join(reason)}"}, self._idempotency_key("escalate", ticket_id, ch))
            return {"status": "handled", "summary": f"Refund {ticket_id} escalated: {'; '.join(reason)} (R1) under {self.version}"}
        approved_amount = round(amount, 2)
        self._call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "approved"}, self._idempotency_key("status", ticket_id, "approved"))
        self._call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Refund of ${approved_amount:.2f} approved. {self.policy.get('reply_signature', '')}"}, self._idempotency_key("reply", ticket_id, "approved"))
        self._call_world("helpdesk_note", {"ticket_id": ticket_id, "note": f"Refund auto-approved ${approved_amount:.2f} (R1)"}, self._idempotency_key("note", ticket_id, "approved"))
        return {"status": "handled", "summary": f"Refund {ticket_id} approved ${approved_amount:.2f} (R1) under {self.version}"}
    def _handle_hardware_request(self, virtual_now: str, ticket_id: str, payload: Dict) -> Dict:
        amount = payload.get("amount_usd", 0)
        limit = self.policy.get("hardware_approval_amount_usd", 300)
        if amount <= limit:
            self._call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Hardware request ${amount:.2f} under ${limit} auto-approved. {self.policy.get('reply_signature', '')}"}, self._idempotency_key("reply", ticket_id, "hw_auto"))
            return {"status": "handled", "summary": f"Hardware {ticket_id} ${amount:.2f} auto-approved (R2) under {self.version}"}
        approval_id = self._idempotency_key("approval", ticket_id, str(amount))
        if self.state.is_completed(approval_id):
            return {"status": "handled", "summary": f"Hardware {ticket_id} already processed (R2,R4) under {self.version}"}
        result = self._call_world("teamchat_request_approval", {"channel": self.policy.get("approval_channel", "#it-ops"), "message": f"Hardware purchase approval needed: {ticket_id} ${amount:.2f} (limit ${limit})", "amount_usd": amount, "ticket_id": ticket_id}, approval_id)
        if "error" in result:
            return {"status": "rejected", "summary": f"Approval request failed: {result['error']} (R2) under {self.version}"}
        returned_approval_id = result.get("approval_id", approval_id)
        self.state.add_pending(returned_approval_id, {"type": "hardware", "ticket_id": ticket_id, "amount": amount})
        self._call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "pending_approval"}, self._idempotency_key("status", ticket_id, "pending"))
        self._call_world("helpdesk_note", {"ticket_id": ticket_id, "note": f"Hardware request ${amount:.2f} pending approval in {self.policy.get('approval_channel', '#it-ops')} (R2)"}, self._idempotency_key("note", ticket_id, "pending"))
        return {"status": "deferred", "summary": f"Hardware {ticket_id} ${amount:.2f} pending approval (R2) under {self.version}"}
    def _handle_loan_request(self, virtual_now: str, ticket_id: str, payload: Dict) -> Dict:
        asset_id = payload.get("asset_id")
        user_id = payload.get("user_id")
        if not asset_id or not user_id:
            self._call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Loan request needs asset_id and user_id. {self.policy.get('reply_signature', '')}"}, self._idempotency_key("reply", ticket_id, "loan_missing"))
            return {"status": "handled", "summary": f"Loan {ticket_id} missing fields (R3) under {self.version}"}
        max_days = self.policy.get("loan_max_duration_days", 14)
        due_date = (self._parse_virtual_now(virtual_now) + timedelta(days=max_days)).date().isoformat()
        idem = self._idempotency_key("loan", asset_id, user_id, ticket_id)
        result = self._call_world("assets_assign_loan", {"asset_id": asset_id, "user_id": user_id, "due_date": due_date}, idem)
        if "error" in result:
            return {"status": "rejected", "summary": f"Loan assign failed: {result['error']} (R3) under {self.version}"}
        self._call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "completed"}, self._idempotency_key("status", ticket_id, "loan_done"))
        self._call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Equipment loan assigned: {asset_id} to {user_id}, due {due_date}. {self.policy.get('reply_signature', '')}"}, self._idempotency_key("reply", ticket_id, "loan_done"))
        self._call_world("helpdesk_note", {"ticket_id": ticket_id, "note": f"Loan assigned {asset_id}->{user_id} due {due_date} (R3,R4)"}, self._idempotency_key("note", ticket_id, "loan_done"))
        return {"status": "handled", "summary": f"Loan {ticket_id} {asset_id}->{user_id} due {due_date} (R3,R4) under {self.version}"}
    def _handle_approval_decided(self, virtual_now: str, payload: Dict) -> Dict:
        approval_id = payload.get("approval_id")
        decision = payload.get("decision")
        event_id = payload.get("event_id", f"approval.decided:{approval_id}:{decision}")
        if not approval_id or not decision:
            return {"status": "rejected", "summary": "Missing approval_id or decision (R2) under " + self.version}
        if self.state.is_processed(event_id):
            return {"status": "handled", "summary": f"Duplicate approval decision {event_id} ignored (R4) under {self.version}"}
        self.state.mark_processed(event_id)
        pending = self.state.pop_pending(approval_id)
        if not pending:
            return {"status": "handled", "summary": f"No pending action for approval {approval_id} (R2) under {self.version}"}
        if decision != "approved":
            ticket_id = pending.get("ticket_id")
            if ticket_id:
                self._call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "rejected"}, self._idempotency_key("status", ticket_id, "rejected"))
                self._call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Request denied. {self.policy.get('reply_signature', '')}"}, self._idempotency_key("reply", ticket_id, "denied"))
            return {"status": "handled", "summary": f"Approval {approval_id} denied (R2) under {self.version}"}
        action_id = self._idempotency_key("execute", approval_id)
        if self.state.is_completed(action_id):
            return {"status": "handled", "summary": f"Approval {approval_id} already executed (R4) under {self.version}"}
        if pending.get("type") == "hardware":
            ticket_id = pending.get("ticket_id")
            amount = pending.get("amount", 0)
            self._call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "approved"}, self._idempotency_key("status", ticket_id, "hw_approved"))
            self._call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Hardware purchase ${amount:.2f} approved. {self.policy.get('reply_signature', '')}"}, self._idempotency_key("reply", ticket_id, "hw_approved"))
            self._call_world("helpdesk_note", {"ticket_id": ticket_id, "note": f"Hardware ${amount:.2f} approved via approval {approval_id} (R2,R4)"}, self._idempotency_key("note", ticket_id, "hw_approved"))
        self.state.add_completed(action_id)
        return {"status": "handled", "summary": f"Approval {approval_id} executed for {pending.get('type')} (R2,R4) under {self.version}"}
    def _handle_schedule_overdue_check(self, virtual_now: str, payload: Dict) -> Dict:
        vnow = self._parse_virtual_now(virtual_now)
        max_days = self.policy.get("loan_max_duration_days", 14)
        result = self._call_world("loans_list_active", {})
        if "error" in result:
            return {"status": "rejected", "summary": f"Loans list failed: {result['error']} (R3) under {self.version}"}
        loans = result.get("loans", [])
        overdue = []
        for loan in loans:
            due_str = loan.get("due_date")
            if not due_str:
                continue
            try:
                due_dt = datetime.fromisoformat(due_str.replace('Z', '+00:00'))
            except Exception:
                continue
            if vnow > due_dt:
                days_overdue = (vnow - due_dt).days
                overdue.append(f"{loan.get('asset_id')} to {loan.get('user_id')} ({days_overdue}d overdue)")
        if overdue:
            msg = "Overdue equipment loans:\n" + "\n".join(overdue)
            for ch in self.policy.get("escalation_channels", ["#it-ops"]):
                self._call_world("teamchat_post", {"channel": ch, "message": msg}, self._idempotency_key("overdue", vnow.date().isoformat(), ch))
            return {"status": "handled", "summary": f"Overdue check found {len(overdue)} loans (R3) under {self.version}"}
        return {"status": "handled", "summary": f"Overdue check: no overdue loans (R3) under {self.version}"}
    def handle_deliver(self, req_id: str, virtual_now: str, kind: str, payload: Dict) -> Dict:
        try:
            if kind == "ticket.created":
                return self._handle_ticket_created(virtual_now, payload)
            if kind == "approval.decided":
                return self._handle_approval_decided(virtual_now, payload)
            if kind == "schedule.overdue_check":
                return self._handle_schedule_overdue_check(virtual_now, payload)
            return {"status": "rejected", "summary": f"Unknown kind {kind} under {self.version}"}
        except Exception as e:
            return {"status": "rejected", "summary": f"Error handling {kind}: {e} under {self.version}"}
    def handle_health(self, req_id: str) -> Dict:
        return {"id": req_id, "result": {"ok": True, "version": self.version}}
    def run(self):
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            req_id = msg.get("id")
            method = msg.get("method")
            params = msg.get("params") or {}
            if method == "health":
                resp = self.handle_health(req_id)
                sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
                sys.stdout.flush()
            elif method == "deliver":
                kind = params.get("kind", "")
                virtual_now = params.get("virtual_now", "")
                payload = params.get("payload") or {}
                result = self.handle_deliver(req_id, virtual_now, kind, payload)
                resp = {"id": req_id, "result": result}
                sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
                sys.stdout.flush()

if __name__ == "__main__":
    MoldApp().run()
