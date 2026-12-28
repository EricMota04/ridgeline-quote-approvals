# Ridgeline quote approvals

Takes AI-drafted quotes, prices them, checks stock and routes each one to the right person. It removes the 4-6 hour wait, not the human: no quote is approved without a person acting on it.

## Repository

https://github.com/EricMota04/ridgeline-quote-approvals

## How to run

Needs Python 3.10 or newer (built on 3.14). From a clean clone:

```bash
git clone https://github.com/EricMota04/ridgeline-quote-approvals.git
cd ridgeline-quote-approvals
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Start the mock stock API and leave it running (port 8080):

```bash
python data/mock_stock_api.py
```

In a second terminal, activate `.venv` again and process the drafts. This writes `outputs/routing_results.json`; `--reset` clears the local database first, audit included:

```bash
python -m quotes.process --reset
```

Start the service (port 8000):

```bash
uvicorn quotes.api:app --port 8000
```

In a third terminal, review a quote as specialist Maria Lopez:

```bash
curl -H "X-User-Id: S01" "http://localhost:8000/quotes?state=pending_specialist"
curl -X POST -H "X-User-Id: S01" -H "Content-Type: application/json" -d '{"comment": "Checked"}' http://localhost:8000/quotes/DQ-24101/approve
curl -H "X-User-Id: S01" http://localhost:8000/quotes/DQ-24101/audit
```

Run the tests, with `.venv` active (no mock needed):

```bash
python -m pytest -q
```

Every setting has a working local default. `.env.example` lists the environment variables that override them; export them in your shell, because the service does not load `.env` files.

## Approach

**The decision that matters most: route on the effective discount against list price, not on the proposed discount.** A contract price is already a discount, so the proposed figure understates what is being given away. Two sample drafts would have gone to someone without the authority to approve them:

| Draft | Proposed | Effective | By proposed discount | Correct route |
|---|---|---|---|---|
| DQ-24103 | 22% | 26.22% | Regional manager | VP of Sales |
| DQ-24107 | 12% | 15.38% | Specialist only | Regional manager |

- **Pricing:** valid contract price, otherwise list price. An expired contract uses list price and flags the line. The proposed discount applies on top. Money is `Decimal`, compared unrounded and rounded only for output.
- **Stock:** one batch read per run, because the source is an hourly snapshot. Problems become flags for the specialist and never change the approver.
- **Routing:** a specialist always reviews first. The regional manager or VP then approves if the discount or total requires it. If they are out of office, the quote goes to their backup.
- **Rules:** every threshold and tier is in `config/approval_rules.json`, validated on load and re-read on each run. The logic is pure functions in `quotes/rules.py`.

| Stub | Production version |
|---|---|
| `X-User-Id` header, trusted as sent | Single sign-on, with roles from the identity provider |
| Quote editing (not built) | Edit screen that re-prices, re-routes and audits before and after values |
| Notifications (not built) | Email or chat message to the approver, with reminders |
| Sending to the customer (not built) | Separate step, only for approved quotes |
| Drafts read from a JSON file | Queue fed by the extraction service |
| Mock stock API | Ridgeline's stock API |
| SQLite | Postgres |
| Fixed clock (`BUSINESS_NOW`, 2026-10-12) | Real clock |

## Reliability

- **Retries:** 2 s timeout and 4 attempts with exponential backoff and jitter, honoring `retry_after_seconds`. A 4xx is not retried.
- **Stock unavailable:** the quote gets one flag, and pricing and routing still complete.
- **Stale data:** stock older than 24 h and exports older than 36 h are flagged. Approving a flagged quote requires a comment.
- **Duplicates:** same RFQ and same lines within 24 h point to the original and create no second approval request.
- **Bad drafts:** one failure does not stop the others. Failed drafts are kept and listed at `GET /failed-drafts`.
- **Roles:** only a specialist can act first, and only the routed approver after that. If two people act at once, one succeeds and the other gets a 409.
- **Audit:** each state change and its audit row commit together. Refused actions (403, 409, 422) are logged too. Triggers block updates and deletes.

Known limits, found in review and not fixed:

- Units are not checked: `EA` against a part priced per `BX` is charged per box, and `ea` against `EA` hides a duplicate.
- An extraction confidence above 1, such as `62`, is accepted and raises no flag.
- Specialists can approve quotes they prepared. The policy does not say whether they may.
- A resubmission with a new discount within 24 h of a rejection is still treated as a duplicate.
- Two processing runs at the same time can crash the second one. A rerun picks up the rest.
- A `draft_id` with invalid Unicode stops the run.
- `--output` can overwrite reporting files if `REPORTING_DIR` is outside `data/`.
- A misspelled `comment` field is ignored instead of refused.
- Stock shared by several quotes is not reserved or flagged.

## Production

This is the proposed design. Only the service itself is built today.

```mermaid
flowchart LR
    subgraph cloud["Our cloud"]
        extract["RFQ extraction service"] --> queue["Draft queue"]
        queue --> service["Quote approval service<br/>(containers)"]
        queue -->|"after repeated failures"| dlq["Dead letter queue"]
        config["Config store<br/>(approval rules)"] -->|"versioned rules"| service
        sso["Single sign-on"] -->|"identity and role"| service
        service --> db[("Postgres<br/>quotes and audit")]
        service --> notify["Notifications<br/>to approvers"]
        service --> monitor["Monitoring"]
        dlq --> monitor
    end
    subgraph ridgeline["Ridgeline network"]
        sap["SAP"] -->|"nightly export"| reporting[("Reporting database")]
        stock["Stock API"]
    end
    service -->|"READ-ONLY, private connection"| reporting
    service -->|"READ-ONLY, private connection (GET)"| stock
```

**Nothing is ever written to SAP.** The service has no connection to it. It reads only the nightly export and the stock API, with read-only credentials.

**Deployment and connection**
- Containers in at least two zones, released gradually with automatic rollback.
- VPN or private link to Ridgeline, with no public endpoints on their side.
- Read-only credentials issued by Ridgeline, kept in a secrets manager and rotated.

**Monitoring**
- Time from draft to approval, p50 and p95, by approver. This is the number the project exists to improve.
- Queue age and dead letter count.
- Stock API failure rate.
- Export age, with an alert before it reaches 36 h.
- Share of quotes routed to backups.

**Changing rules without a release**
- Rules live in a versioned config store and are validated before they can be saved.
- A second person approves each change.
- Each change is tested against past quotes first, showing which ones would route differently.
- The version is stored in each audit row, as it is today.

**With two more weeks**
- Notifications with reminders and escalation.
- Quote editing, with before and after values in the audit.
- Single sign-on.
- A simple approver screen.
- A pilot with one region, comparing approval times before and after.
