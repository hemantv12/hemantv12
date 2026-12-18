# EARNORA — self-hosted starter platform

A source-controlled, locally runnable global work marketplace foundation. It uses **FastAPI + SQLite + plain HTML/CSS/JavaScript**. No paid website builder, paid UI kit, hosted database, or required third-party service is included.

> This is a functional first implementation of the EARNORA brief, not a certified production fintech platform. Use it on a local machine first. A public launch requires a production database, HTTPS, provider approval, legal review, monitoring, backups and an external security review.

## What works in this build

- Public EARNORA landing page and a live database-backed summary (no invented member, client, or job counters).
- Member, client and administrator roles with password hashing, HTTP-only sessions, CSRF token checking, role checks and basic sign-in throttling.
- Email verification links when Resend is configured; local development also exposes a one-time verification link for testing.
- Member onboarding with skills/language profile, account review status and ₹299 monthly membership state.
- Client project creation, funding-reference submission, administrator funding verification, member applications, client selection, work submission, review and approval.
- Client-funded microtask campaigns, maximum submission limits, one submission per member/task, review and approval.
- Immutable, balanced double-entry ledger for confirmed client funding, membership revenue, worker payable balances, platform commission and payout holds.
- Member wallet, payout requests, withdrawal threshold, admin approval, failed payout release and paid status requiring a real transfer reference.
- Admin overview, funding queue, payout queue, user review, platform settings, ledger integrity check, analytics and audit log.
- In-app notifications, support tickets and integration-status transparency.
- Manual funding and manual bank/UPI payout operations for this first release. Online gateway checkout, international payout routing, affiliate tracking and automated email are not falsely represented as connected.

## Run locally (free)

Requirements: Python 3.11 or newer. On macOS, extract the ZIP, open the `earnora` folder, then double-click `Start EARNORA.command`. If macOS blocks it, Control-click the file, choose Open, then choose Open again. Keep the Terminal window open while using the site. When the server says it is running, visit <http://127.0.0.1:8000>.

### 1. Create and activate a virtual environment

```bash
python -m venv .venv
# macOS / Linux
source .venv/bin/activate
# Windows PowerShell
# .venv\Scripts\Activate.ps1
```

### 2. Install the open-source dependencies

```bash
pip install -r requirements.txt
```

### 3. Configure environment

```bash
cp .env.example .env
```

Edit `.env`. Choose a long, unique administrator password (at least 10 characters):

```dotenv
EARNORA_ENV=development
EARNORA_DB_PATH=./data/earnora.sqlite3
EARNORA_COOKIE_SECURE=false
EARNORA_PUBLIC_URL=http://127.0.0.1:8000
EARNORA_ADMIN_EMAIL=admin@yourdomain.com
EARNORA_ADMIN_PASSWORD=replace-with-a-long-random-password
```

For local development, `COOKIE_SECURE=false` is acceptable on localhost only. For production, serve through HTTPS and set it to `true`. Never publish `.env` or commit secrets.

### 4. Start EARNORA

```bash
uvicorn earnora.main:app --reload --env-file .env
```

Open <http://127.0.0.1:8000>. API docs are at <http://127.0.0.1:8000/api/docs>. The first startup creates the database and inserts the admin account if the configured admin email does not already exist.

If you prefer not to set an admin password in `.env`, remove both admin bootstrap variables and create an administrator interactively:

```bash
python -m earnora.create_admin --email admin@yourdomain.com
```

## Core operating workflow

### Member

1. Register as a member.
2. Verify the email link (Resend, or the local development link).
3. An authorized administrator performs the separate account/KYC review and marks the account verified only after an appropriate real-world check.
4. Submit the ₹299 membership payment reference using official instructions. Membership activates only after the admin has independently verified receipt.
5. Browse the funded project and microtask marketplace, apply/submit, and wait for client review.
6. Approved work is posted to the immutable ledger after the platform commission is calculated.
7. Request a withdrawal once the verified account and minimum-balance requirements are met.

### Client

1. Register as a client.
2. Create a project or microtask.
3. Transfer the full budget using funding instructions configured by the platform operator.
4. Submit the real bank/provider transaction reference.
5. The administrator verifies the funds against the actual statement and confirms the funding request. Only then will the opportunity become visible.
6. Review submissions and approve eligible work. The worker's net amount and platform commission are recorded in a balanced ledger transaction.

### Administrator

1. Review each funding reference against the real bank/provider account before confirming it.
2. Review member email/account verification separately. Do not collect identity documents in this application; use a compliant verification provider/workflow.
3. Review payout eligibility and approve a request.
4. Process the actual bank/UPI transfer outside this first build.
5. Record the genuine transfer reference before marking the payout as paid. The ledger then clears the payout hold.
6. Use Analytics and Audit log to reconcile financial and administrative events.

## Important financial rules

- New member subscription fees are posted to `membership_revenue`; they are never routed to existing members.
- Client project/task funds are posted to `client_escrow` only after a funding request is confirmed by an administrator.
- Approved work moves value from client escrow to member payable and platform commission in one balanced ledger transaction.
- A payout request moves member payable into payout hold. It does **not** mark a payment as sent.
- A payout is marked paid only with an externally confirmed transfer reference.
- Ledger rows and ledger transaction headers are protected by SQLite triggers from updates/deletes. Corrections must be recorded as new reversing transactions.
- Financial amounts are stored as integer minor units (paise) to avoid floating point accounting errors.

## Optional email verification

Create a Resend account only if you choose to use email delivery. Configure these environment variables:

```dotenv
RESEND_API_KEY=re_...
EARNORA_FROM_EMAIL=EARNORA <verify@yourdomain.com>
EARNORA_PUBLIC_URL=https://your-domain.example
```

The sender domain must be verified with the provider. Without these values, email is reported as not configured; in local development only, the application returns a one-time email verification/reset link so you can test the flow.

## Integrations not live yet

The Integration screen reports these honestly:

- Razorpay/Cashfree checkout: not connected. This version accepts manually submitted references and requires an administrator to verify real receipt. Do not accept public client/member funds until the correct merchant account, payment APIs, order mapping, signature validation and reconciliation are implemented and tested.
- Razorpay webhook route: validates the signature and records the event ID if configured, but intentionally does not credit funds without matched order mapping and reconciliation.
- Automated payouts: not connected. Manual admin-recorded transfers only.
- Google OAuth: not configured.
- Affiliate networks: not configured; add only programs that have approved publisher accounts and permit the intended tracking/redistribution.
- SMS/WhatsApp: not configured.
- International payouts and multi-currency settlement: database columns allow currency separation, but actual FX/routing/provider support is not implemented.

## Production deployment checklist

Before public launch:

- Replace SQLite with managed PostgreSQL and review the transaction/concurrency implementation for the chosen database.
- Add formal migrations (Alembic or equivalent), automated backups, restore drills and disaster recovery.
- Set HTTPS, secure cookies, origin allow-listing, edge rate-limiting and persistent session revocation.
- Implement verified payment order creation, signed webhooks, per-order idempotency and provider-to-ledger reconciliation for each enabled country/currency.
- Use a licensed/approved payout provider and its KYC, beneficiary verification, sanctions and payout status callbacks.
- Add regulated escrow/safeguarding arrangements only if the chosen provider and jurisdiction legally support them. This software does not itself provide escrow or custody.
- Add a separate background worker/queue for scheduled email, reminders, payout batches and retries; add operational alerts and dead-letter handling.
- Add professional security testing, privacy policy/terms review, tax and marketplace classification review, consumer protection review and required registrations.
- Configure secure file uploads, malware scanning and object storage before allowing user uploads.
- Add dispute-resolution workflows, refund workflows, membership cancellation/renewal, affiliate attribution, digital product checkout and comprehensive tests.
- Do not publish unverified testimonials, income claims, fake statistics or unfunded jobs.

## Tests

```bash
pytest -q
```

The tests use a temporary SQLite database and local test users. They do not process real money.

## Project structure

```text
earnora/
  earnora/
    main.py               FastAPI routes and financial workflow
    db.py                 SQLite connection and schema bootstrap
    create_admin.py       Interactive administrator creation
    static/
      index.html          Public website + application shell
      styles.css          Responsive dark fintech UI
      app.js              Auth, dashboards and API interactions
  database/schema.sql     Relational schema and immutable-ledger triggers
  tests/                  API and ledger tests
  .env.example            Environment variable template
  Dockerfile              Container starter
```

## Quick-start scripts

- Windows: double-click `run_windows.bat` (Python 3.11+ must be installed).
- macOS/Linux: run `./run_mac_linux.sh` from Terminal.

These scripts create a virtual environment, install the free dependencies and start the local app. To use the administrator workspace, create the first admin once using the `python -m earnora.create_admin --email ...` command above (stop the web server before running that command if it is already active).
