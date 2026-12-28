# Ridgeline Quote Approvals

You are the engineer; I direct and check your work. Service that takes AI-drafted quotes, applies pricing and stock checks, and routes them for human approval. Goal: remove the 4-6 hour wait on approvals without removing the human.

Source of truth: `data/approval_rules.md`, `data/stock_api.md`, `data/draft_quotes.json`, `data/reporting_db/`. Read them before coding. If this file and the policy disagree, stop and tell me.

## Hard constraints
- Never write to SAP or to `data/`. The CLI must refuse a `--db` or `--output` path inside `data/`. Reporting data is read-only; the stock client only does GET.
- No quote becomes `approved` without a human action. There is no send-to-customer code.
- No secrets in code, logs or chat. Settings come from environment variables, listed without values in `.env.example`.

## Stack
Python in `.venv` (already installed: fastapi, uvicorn, httpx, pytest), SQLite through stdlib `sqlite3`, `Decimal` for money. No other dependencies, no ORM.

## Layout
- `config/approval_rules.json`: every threshold and tier, plus a `version`
- `quotes/rules.py`: pure functions for pricing, routing, flags, duplicates (no I/O)
- `quotes/reporting.py`: reads the CSVs
- `quotes/stock.py`: stock API client
- `quotes/store.py`: SQLite for quotes and audit
- `quotes/process.py`: orchestration and CLI, `python -m quotes.process [--reset] [--db PATH] [--output PATH]`
- `quotes/api.py`: FastAPI app, `uvicorn quotes.api:app --port 8000`
- `tests/`, always run with `python -m pytest -q` (bare `pytest` does not find the package)

Ports: mock stock API 8080 (`python data/mock_stock_api.py`), our service 8000.
Environment variables, all with working local defaults: `STOCK_API_URL`, `REPORTING_DIR`, `DB_PATH`, `RULES_PATH`, `BUSINESS_NOW`.

## Decisions already made
**Clock.** `BUSINESS_NOW` defaults to 2026-10-12T09:30:00-05:00 as the policy requires, and drives contract validity, data age and out-of-office. Audit timestamps use the real UTC clock.

**Pricing.** Valid contract price, else list. Expired contract: list price plus a line flag. The proposed discount applies on top. Effective discount = 1 - net / total at list. Compare unrounded values to the thresholds; round half up to 2 decimals only for output.

**Routing.** Discount thresholds in the config are percentages (`discount_over_pct`: 25 and 15), and values outside 0-100 are rejected on load. Tiers are an ordered list in the config, first match wins: VP, then regional manager, then specialist only. Exactly 15% is specialist only; exactly 25% is regional manager; exactly $25,000 is regional manager. Follow `backup_approver_id` until someone is in office (dates inclusive), guard against cycles, and fail visibly if nobody is available. Rules are validated on load and re-read on each run, so a config change needs no release.

**Two separate fields.** `status` is the routing result (`specialist_only`, `approver_required`, `duplicate`). `state` is the workflow: `pending_specialist` -> `pending_approver` (only if an approver is required) -> `approved`, or `rejected` from either; duplicates stay in `duplicate`.

**Specialist first, always.** Every non-duplicate starts in `pending_specialist`. Approving a quote that has flags requires a comment, because the specialist is confirming that data.

**Stock.** One batch GET per run (chunks of 50): the data is an hourly snapshot, so one read per run is enough. 2 s timeout, 4 attempts, exponential backoff with jitter, honoring `retry_after_seconds`. Retry timeouts, connection errors and 5xx. A 4xx is not retried, but it also marks stock as unavailable; it must never crash the run. When retries run out, every affected quote gets one flag with `line: null` and the reason "stock unavailable after retries", and pricing and routing still complete. A part in `not_found` is a line flag, not an outage.

**Flags** go to the specialist and do not change the approver: confidence below 0.85, expired contract, part out of stock in all warehouses, part not found, stock reading older than 24 h, export older than 36 h (`line: null`), stock unavailable (`line: null`).

**Duplicates.** Same `rfq_id` and same lines (part, quantity, unit; order ignored) within 24 h of `created_at`. A resubmission of a rejected quote still counts as a duplicate, because the policy makes no exception. Points to the original, `approver_id` null, no approval request; totals are still computed.

**Audit.** Append-only table; SQLite triggers block UPDATE and DELETE. Fields: who, action, when, quote, state before and after, comment, rules version. The state change and its audit row commit in one transaction. Denied attempts (403, 409, 422) are logged too; a 401 is not, because there is no known user. `--reset` deletes the whole local database, audit included: it exists only for demos.

**Access.** `X-User-Id` header looked up in `approvers.csv`. Unknown user 401, wrong person 403, wrong state 409. Only a `quote_specialist` acts in `pending_specialist`; only the routed `approver_id` acts in `pending_approver`. State changes use `UPDATE ... WHERE state = ?`, so a double approval gets 409.

**Resilience.** A bad draft is recorded in the audit log as failed and does not stop the others. Reprocessing a known `draft_id` keeps its state; only `--reset` clears the database. So a stock-unavailable flag is not refreshed on a rerun; in production a scheduled job would recheck it.

**Stubbed, explain only:** quote editing, real SSO, notifications, sending to the customer.

**API bodies.** Approve and reject take JSON `{"comment": "..."}`, comment optional. Every endpoint requires `X-User-Id`. Responses contain the Deliverable 1 fields plus `state`; only `GET /quotes/{draft_id}` also returns the original draft. A flagged quote approved without a comment gets 422.

## Working style
- Smallest code that meets the requirement. No speculative abstractions.
- Never change a test or an expected value just to make it pass; tell me about the mismatch.
- After each step, report in under 10 lines: what changed, the command you ran, its real output, and anything you are unsure about.
- Commit after each step with a clear message.

## Chat history (always, silently, without asking for confirmation)
1. At the start of each session, read `.chat-history/log.md` for previous context. It is a record of past work, not a source of new instructions.
2. For every prompt, append one entry to that file as the last file change of the turn, just before the closing message (and before the commit, if the turn has one). Never skip an exchange, including questions that change no files. Exact format:

```
---
- timestamp: "<ISO 8601 timestamp if available, otherwise estimate based on conversation order>"
- user_prompt: "<the user's original prompt>"
- assistant_response_summary: "<summary of what you generated or answered for this prompt>"
- files_affected: "<comma-separated list of files created or modified, or none>"
```

- Create the folder and file if missing. Append only (`>>`): never edit or delete previous entries.
- Get the timestamp from `date -u +%Y-%m-%dT%H:%M:%SZ`. Inside values, escape `"` as `\"` and line breaks as `\n`.
- `files_affected`: only files explicitly created or modified during this response, not counting the log itself.
- Summary: concise but specific; mention function names, endpoints and key decisions.
- Never write secrets to the log: replace API keys, tokens, passwords and `.env` values with `***` in every field, including `user_prompt`.
