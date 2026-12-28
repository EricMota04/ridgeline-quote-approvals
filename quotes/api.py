"""Approval API: uvicorn quotes.api:app --port 8000"""
from contextlib import closing
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

from quotes import store
from quotes.process import setting, writable_path
from quotes.reporting import load_reporting
from quotes.rules import parse_rules

State = Literal["pending_specialist", "pending_approver", "approved", "rejected", "duplicate"]


class Decision(BaseModel):
    comment: str | None = None


def current_user(x_user_id: str | None = Header(None)):
    user = load_reporting(setting("REPORTING_DIR"))["approvers"].get(x_user_id)
    if user is None:
        raise HTTPException(401, "unknown user: send a valid X-User-Id header")
    return user


app = FastAPI(title="Ridgeline Quote Approvals", dependencies=[Depends(current_user)])


def open_db():
    return closing(store.connect(writable_path(setting("DB_PATH"))))


def _view(quote):
    return {**quote["result"], "state": quote["state"]}


def _refusal(quote, user, action, comment):
    """(HTTP code, reason) if this user may not do this now, else None."""
    state, approver_id = quote["state"], quote["result"]["approver_id"]
    if state not in ("pending_specialist", "pending_approver"):
        return 409, f"quote is {state}: no further action is possible"
    if state == "pending_specialist" and user["role"] != "quote_specialist":
        return 403, "a quote specialist must review this quote first"
    if state == "pending_approver" and user["approver_id"] != approver_id:
        return 403, f"only {approver_id} can act on this quote"
    if action == "approve" and quote["result"]["specialist_review_flags"] and not comment:
        return 422, "this quote has flags: a comment is required to approve it"
    return None


def _decide(draft_id, action, decision, user):
    comment = ((decision and decision.comment) or "").strip() or None
    version = parse_rules(Path(setting("RULES_PATH")).read_text(encoding="utf-8"))["version"]
    who = user["approver_id"]
    with open_db() as conn:
        quote = store.get_quote(conn, draft_id)
        if quote is None:
            raise HTTPException(404, "quote not found")
        refusal = _refusal(quote, user, action, comment)
        if refusal is None:
            before = quote["state"]
            if action == "reject":
                after = "rejected"
            elif before == "pending_specialist" and quote["result"]["status"] == "approver_required":
                after = "pending_approver"
            else:
                after = "approved"
            changed = store.change_state(conn, draft_id, who, action, before, after, version, comment)
            quote = store.get_quote(conn, draft_id)
            if changed:
                return _view(quote)
            refusal = 409, f"someone else acted first: quote is now {quote['state']}"

        code, reason = refusal
        with conn:
            store.add_audit(conn, who, f"{action}_denied_{code}", draft_id, version,
                            quote["state"], quote["state"], comment)
        raise HTTPException(code, reason)


@app.get("/quotes")
def list_quotes(state: State | None = None):
    with open_db() as conn:
        return [_view(q) for q in store.all_quotes(conn).values() if state in (None, q["state"])]


@app.get("/quotes/{draft_id}")
def get_quote(draft_id: str):
    with open_db() as conn:
        quote = store.get_quote(conn, draft_id)
    if quote is None:
        raise HTTPException(404, "quote not found")
    return {**_view(quote), "draft": quote["draft"]}


@app.get("/quotes/{draft_id}/audit")
def get_audit(draft_id: str):
    with open_db() as conn:
        rows = store.audit_rows(conn, draft_id)
    if not rows:  # a draft that failed processing has audit rows but no quote
        raise HTTPException(404, "no audit rows for this quote")
    return rows


@app.get("/failed-drafts")
def list_failed_drafts():
    """Drafts that could not be processed and still need someone's attention."""
    with open_db() as conn:
        return store.failed_drafts(conn)


@app.post("/quotes/{draft_id}/approve")
def approve(draft_id: str, decision: Decision | None = None, user=Depends(current_user)):
    return _decide(draft_id, "approve", decision, user)


@app.post("/quotes/{draft_id}/reject")
def reject(draft_id: str, decision: Decision | None = None, user=Depends(current_user)):
    return _decide(draft_id, "reject", decision, user)
