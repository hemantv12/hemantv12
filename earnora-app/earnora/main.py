from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

from fastapi import FastAPI, HTTPException, Request as FastAPIRequest, Depends
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr, Field, field_validator

from .db import connect, init_db, transaction, BASE_DIR, IntegrityError, DatabaseError, DATABASE_URL

APP_VERSION = "0.1.0"
LOGIN_ATTEMPTS: dict[str, list[float]] = {}
CURRENCY_DEFAULT = "INR"
SESSION_DAYS = int(os.getenv("EARNORA_SESSION_DAYS", "7"))
COOKIE_SECURE = os.getenv("EARNORA_COOKIE_SECURE", "false").lower() == "true"
ENVIRONMENT = os.getenv("EARNORA_ENV", "development").lower()

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    email = os.getenv("EARNORA_ADMIN_EMAIL", "").strip().lower()
    password = os.getenv("EARNORA_ADMIN_PASSWORD", "")
    if email and password:
        conn = connect()
        try:
            existing = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
            if not existing:
                conn.execute("INSERT INTO users(id,full_name,email,role,email_verified,verification_status,password_hash) VALUES(?,?,?,?,?,?,?)",
                             (uid(), "EARNORA Administrator", email, "admin", 1, "verified", hash_password(password)))
        finally:
            conn.close()
    yield


app = FastAPI(title="EARNORA API", version=APP_VERSION, docs_url="/api/docs", redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "earnora" / "static")), name="static")


# ----------------------------- utility functions -----------------------------

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or now_utc()).isoformat(timespec="seconds")


def uid() -> str:
    return str(uuid.uuid4())


def json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def parse_json(value: str | None, fallback: Any = None) -> Any:
    try:
        return json.loads(value) if value else (fallback if fallback is not None else [])
    except (TypeError, json.JSONDecodeError):
        return fallback if fallback is not None else []


def to_minor(value: Any) -> int:
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        raise HTTPException(422, "Enter a valid amount.")
    if amount <= 0:
        raise HTTPException(422, "Amount must be greater than zero.")
    return int(amount * 100)


def from_minor(value: int | None) -> str:
    return f"{(Decimal(value or 0) / 100):.2f}"


def hash_password(password: str) -> str:
    if len(password) < 10:
        raise HTTPException(422, "Use a password with at least 10 characters.")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"pbkdf2_sha256$310000${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, rounds, salt_hex, digest_hex = stored.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(rounds))
        return hmac.compare_digest(candidate.hex(), digest_hex)
    except Exception:
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM platform_settings WHERE key=?", (key,)).fetchone()
    return str(row["value"]) if row else default


def audit(conn: sqlite3.Connection, actor: str | None, action: str, target_type: str | None = None,
          target_id: str | None = None, metadata: dict[str, Any] | None = None, ip: str | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_logs(actor_user_id,action,target_type,target_id,metadata_json,ip_address) VALUES(?,?,?,?,?,?)",
        (actor, action, target_type, target_id, json_dump(metadata or {}), ip),
    )


def notify(conn: sqlite3.Connection, user_id: str, title: str, body: str, kind: str = "info") -> None:
    conn.execute("INSERT INTO notifications(id,user_id,title,body,kind) VALUES(?,?,?,?,?)",
                 (uid(), user_id, title, body, kind))


def ledger_post(conn: sqlite3.Connection, idempotency_key: str, reference_type: str, reference_id: str,
                memo: str, entries: list[dict[str, Any]], actor: str | None = None) -> str:
    if conn.execute("SELECT 1 FROM ledger_transactions WHERE idempotency_key=?", (idempotency_key,)).fetchone():
        raise HTTPException(409, "This financial event was already recorded.")
    totals: dict[str, list[int]] = {}
    for item in entries:
        currency = item["currency"]
        totals.setdefault(currency, [0, 0])
        totals[currency][0] += int(item.get("debit_minor", 0))
        totals[currency][1] += int(item.get("credit_minor", 0))
    if not entries or any(debit != credit or debit <= 0 for debit, credit in totals.values()):
        raise HTTPException(500, "Financial transaction failed balance validation.")
    tx_id = uid()
    conn.execute(
        "INSERT INTO ledger_transactions(id,idempotency_key,reference_type,reference_id,memo,created_by) VALUES(?,?,?,?,?,?)",
        (tx_id, idempotency_key, reference_type, reference_id, memo, actor),
    )
    for item in entries:
        conn.execute(
            "INSERT INTO ledger_entries(transaction_id,account_code,owner_user_id,currency,debit_minor,credit_minor) VALUES(?,?,?,?,?,?)",
            (tx_id, item["account_code"], item.get("owner_user_id"), item["currency"],
             int(item.get("debit_minor", 0)), int(item.get("credit_minor", 0))),
        )
    return tx_id


def balance(conn: sqlite3.Connection, account: str, owner_user_id: str | None, currency: str = "INR",
            reference_type: str | None = None, reference_id: str | None = None) -> int:
    sql = "SELECT COALESCE(SUM(credit_minor-debit_minor),0) AS bal FROM ledger_entries WHERE account_code=? AND currency=? AND owner_user_id IS ?"
    params: list[Any] = [account, currency, owner_user_id]
    if reference_type:
        sql += " AND transaction_id IN (SELECT id FROM ledger_transactions WHERE reference_type=?)"
        params.append(reference_type)
    if reference_id:
        sql += " AND transaction_id IN (SELECT id FROM ledger_transactions WHERE reference_id=?)"
        params.append(reference_id)
    return int(conn.execute(sql, params).fetchone()["bal"])


def user_public(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    d.pop("password_hash", None)
    d["skills"] = parse_json(d.pop("skills_json", "[]"))
    d["languages"] = parse_json(d.pop("languages_json", '["English"]'))
    return d


def send_email(to: str, subject: str, html: str) -> bool:
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    from_email = os.getenv("EARNORA_FROM_EMAIL", "").strip()
    if not api_key or not from_email:
        return False
    payload = json_dump({"from": from_email, "to": [to], "subject": subject, "html": html}).encode()
    req = Request("https://api.resend.com/emails", data=payload, method="POST",
                  headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=10) as response:
            return 200 <= response.status < 300
    except (URLError, HTTPError, TimeoutError):
        return False


def make_verification(conn: sqlite3.Connection, user_id: str, email: str) -> str | None:
    raw = secrets.token_urlsafe(32)
    conn.execute("INSERT INTO email_verification_tokens(id,user_id,token_hash,expires_at) VALUES(?,?,?,?)",
                 (uid(), user_id, token_hash(raw), iso(now_utc() + timedelta(hours=24))))
    public_url = os.getenv("EARNORA_PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")
    link = f"{public_url}/?verify={raw}"
    sent = send_email(email, "Verify your EARNORA email", f"<p>Welcome to EARNORA.</p><p><a href='{link}'>Verify your email</a></p><p>This link expires in 24 hours.</p>")
    if sent:
        return None
    return link if ENVIRONMENT == "development" else None


def create_session(conn: sqlite3.Connection, response, user_id: str, request: FastAPIRequest) -> str:
    raw = secrets.token_urlsafe(48)
    csrf = secrets.token_urlsafe(24)
    expires = now_utc() + timedelta(days=SESSION_DAYS)
    conn.execute("INSERT INTO sessions(id,user_id,token_hash,csrf_token,expires_at,user_agent) VALUES(?,?,?,?,?,?)",
                 (uid(), user_id, token_hash(raw), csrf, iso(expires), request.headers.get("user-agent", "")[:300]))
    response.set_cookie("earnora_session", raw, httponly=True, secure=COOKIE_SECURE, samesite="strict",
                        max_age=SESSION_DAYS * 86400, path="/")
    response.set_cookie("earnora_csrf", csrf, httponly=False, secure=COOKIE_SECURE, samesite="strict",
                        max_age=SESSION_DAYS * 86400, path="/")
    return csrf


def current_user(request: FastAPIRequest) -> dict[str, Any]:
    raw = request.cookies.get("earnora_session")
    if not raw:
        raise HTTPException(401, "Please sign in to continue.")
    conn = connect()
    try:
        row = conn.execute(
            "SELECT u.*,s.id AS session_id,s.csrf_token FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires_at>?",
            (token_hash(raw), iso()),
        ).fetchone()
    finally:
        conn.close()
    if not row or row["status"] != "active":
        raise HTTPException(401, "Your session has expired. Please sign in again.")
    result = user_public(row)
    result["session_id"] = row["session_id"]
    result["csrf_token"] = row["csrf_token"]
    return result


def require_role(user: dict[str, Any], *roles: str) -> None:
    if user["role"] not in roles:
        raise HTTPException(403, "You do not have permission to perform this action.")


def require_eligible_member(user: dict[str, Any], conn: sqlite3.Connection) -> None:
    if user["role"] != "member":
        raise HTTPException(403, "This action is available to member accounts only.")
    if not user["email_verified"]:
        raise HTTPException(403, "Verify your email before applying for paid work.")
    if user["verification_status"] != "verified":
        raise HTTPException(403, "Account verification is pending. Contact support or wait for admin review.")
    sub = conn.execute("SELECT id FROM subscriptions WHERE user_id=? AND status='active' AND period_end>? ORDER BY created_at DESC LIMIT 1",
                       (user["id"], iso())).fetchone()
    if not sub:
        raise HTTPException(403, "An active ₹299/month Standard membership is required to apply for work.")


def client_project_or_404(conn: sqlite3.Connection, project_id: str, client_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM projects WHERE id=? AND client_id=?", (project_id, client_id)).fetchone()
    if not row:
        raise HTTPException(404, "Project not found.")
    return row


def release_approved_work(conn: sqlite3.Connection, gross_minor: int, currency: str, client_id: str,
                          member_id: str, reference_type: str, reference_id: str, actor: str,
                          escrow_reference_id: str | None = None) -> tuple[int, int]:
    escrow = balance(conn, "client_escrow", client_id, currency, reference_type, escrow_reference_id or reference_id)
    if escrow < gross_minor:
        raise HTTPException(409, "The cleared project budget is insufficient to release this payment.")
    pct = Decimal(get_setting(conn, "platform_commission_percent", "10")) / Decimal(100)
    fee = int((Decimal(gross_minor) * pct).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    net = gross_minor - fee
    if net <= 0:
        raise HTTPException(422, "Commission configuration leaves no payable amount.")
    ledger_post(conn, f"release:{reference_type}:{reference_id}:{member_id}", reference_type, reference_id,
                "Approved work payout and platform commission", [
                    {"account_code": "client_escrow", "owner_user_id": client_id, "currency": currency, "debit_minor": gross_minor},
                    {"account_code": "member_payable", "owner_user_id": member_id, "currency": currency, "credit_minor": net},
                    {"account_code": "platform_revenue", "owner_user_id": None, "currency": currency, "credit_minor": fee},
                ], actor)
    return net, fee


def limit_amount(value: int, maximum: int = 100000000) -> int:
    if value <= 0 or value > maximum:
        raise HTTPException(422, "The requested amount is outside the allowed range.")
    return value


def check_login_rate_limit(ip: str) -> None:
    import time
    now = time.time()
    recent = [stamp for stamp in LOGIN_ATTEMPTS.get(ip, []) if now - stamp < 600]
    LOGIN_ATTEMPTS[ip] = recent
    if len(recent) >= 10:
        raise HTTPException(429, "Too many sign-in attempts. Please try again in 10 minutes.")


def record_login_failure(ip: str) -> None:
    import time
    LOGIN_ATTEMPTS.setdefault(ip, []).append(time.time())


# ------------------------------ request models -------------------------------
class RegisterIn(BaseModel):
    full_name: str = Field(min_length=2, max_length=100)
    email: EmailStr
    phone: str | None = Field(default=None, max_length=30)
    country: str = Field(default="India", min_length=2, max_length=80)
    password: str = Field(min_length=10, max_length=128)
    role: str = "member"
    skills: list[str] = Field(default_factory=list, max_length=30)
    languages: list[str] = Field(default_factory=lambda: ["English"], max_length=15)

    @field_validator("role")
    @classmethod
    def valid_role(cls, value: str) -> str:
        if value not in {"member", "client"}:
            raise ValueError("Choose member or client.")
        return value


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class ProjectIn(BaseModel):
    title: str = Field(min_length=5, max_length=140)
    category: str = Field(min_length=2, max_length=60)
    description: str = Field(min_length=30, max_length=12000)
    skills: list[str] = Field(default_factory=list, max_length=20)
    country_scope: str = Field(default="Worldwide", max_length=80)
    language: str = Field(default="English", max_length=40)
    budget: Decimal
    deadline: str | None = None


class ApplyIn(BaseModel):
    cover_note: str = Field(min_length=20, max_length=3000)


class ProjectSubmitIn(BaseModel):
    submission_text: str = Field(min_length=20, max_length=10000)
    attachment_url: str | None = Field(default=None, max_length=1000)


class MicrotaskIn(BaseModel):
    title: str = Field(min_length=5, max_length=140)
    category: str = Field(min_length=2, max_length=60)
    instructions: str = Field(min_length=30, max_length=8000)
    quality_rules: str = Field(min_length=10, max_length=3000)
    required_skills: list[str] = Field(default_factory=list, max_length=20)
    reward: Decimal
    max_submissions: int = Field(ge=1, le=10000)


class TaskSubmitIn(BaseModel):
    response_text: str = Field(min_length=20, max_length=8000)
    evidence_url: str | None = Field(default=None, max_length=1000)


class FundingIn(BaseModel):
    external_reference: str = Field(min_length=4, max_length=120)
    proof_note: str | None = Field(default=None, max_length=1000)


class ReviewIn(BaseModel):
    decision: str
    note: str | None = Field(default=None, max_length=1000)

    @field_validator("decision")
    @classmethod
    def valid_decision(cls, value: str) -> str:
        if value not in {"approve", "reject", "flag"}:
            raise ValueError("Decision must be approve, reject, or flag.")
        return value


class PayoutIn(BaseModel):
    amount: Decimal
    method: str = Field(min_length=3, max_length=40)
    destination_label: str = Field(min_length=4, max_length=100)


class AdminFundingReviewIn(BaseModel):
    decision: str
    note: str | None = Field(default=None, max_length=1000)


class AdminPayoutIn(BaseModel):
    decision: str
    external_reference: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=1000)


class AdminUserUpdateIn(BaseModel):
    verification_status: str | None = None
    email_verified: bool | None = None
    status: str | None = None


class SettingsIn(BaseModel):
    platform_commission_percent: Decimal | None = None
    minimum_withdrawal_minor: int | None = None
    funding_instructions: str | None = Field(default=None, max_length=2000)
    payout_day: str | None = None
    maintenance_mode: bool | None = None


class TicketIn(BaseModel):
    subject: str = Field(min_length=5, max_length=140)
    message: str = Field(min_length=20, max_length=5000)


# -------------------------------- middleware ---------------------------------
@app.middleware("http")
async def security_and_csrf(request: FastAPIRequest, call_next):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not request.url.path.startswith("/api/webhooks/") and request.url.path not in {"/api/auth/login", "/api/auth/register", "/api/auth/forgot-password", "/api/auth/reset-password", "/api/auth/verify-email"}:
        cookie = request.cookies.get("earnora_csrf")
        header = request.headers.get("x-csrf-token")
        if not cookie or not header or not hmac.compare_digest(cookie, header):
            return JSONResponse({"detail": "Security token missing or invalid. Refresh the page and retry."}, status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: https:; connect-src 'self'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# -------------------------------- public API ---------------------------------
@app.get("/")
def home():
    return FileResponse(BASE_DIR / "earnora" / "static" / "index.html")


@app.get("/health")
def health():
    return {"status": "ok", "app": "EARNORA", "version": APP_VERSION}


@app.get("/api/public/summary")
def public_summary():
    conn = connect()
    try:
        return {
            "members": int(conn.execute("SELECT COUNT(*) n FROM users WHERE role='member' AND status='active'").fetchone()["n"]),
            "clients": int(conn.execute("SELECT COUNT(*) n FROM users WHERE role='client' AND status='active'").fetchone()["n"]),
            "open_projects": int(conn.execute("SELECT COUNT(*) n FROM projects WHERE status='open'").fetchone()["n"]),
            "open_tasks": int(conn.execute("SELECT COUNT(*) n FROM microtasks WHERE status='open'").fetchone()["n"]),
            "completed_projects": int(conn.execute("SELECT COUNT(*) n FROM projects WHERE status='completed'").fetchone()["n"]),
            "currency": get_setting(conn, "base_currency", "INR"),
            "membership_price": from_minor(int(get_setting(conn, "membership_price_minor", "29900"))),
        }
    finally:
        conn.close()


@app.get("/api/public/settings")
def public_settings():
    conn = connect()
    try:
        return {
            "membership_price": from_minor(int(get_setting(conn, "membership_price_minor", "29900"))),
            "currency": get_setting(conn, "membership_currency", "INR"),
            "commission_percent": get_setting(conn, "platform_commission_percent", "10"),
            "minimum_withdrawal": from_minor(int(get_setting(conn, "minimum_withdrawal_minor", "50000"))),
            "payout_day": get_setting(conn, "payout_day", "Wednesday"),
            "funding_instructions": get_setting(conn, "funding_instructions", "Contact support for payment instructions."),
            "trust_note": "Earnings are generated only from funded client work or confirmed partner commissions. Income is not guaranteed.",
        }
    finally:
        conn.close()


@app.get("/api/integrations")
def integration_status():
    return {
        "email": {"status": "connected" if os.getenv("RESEND_API_KEY") and os.getenv("EARNORA_FROM_EMAIL") else "not_configured", "provider": "Resend", "purpose": "Verification and notification email"},
        "payments": {"status": "scaffold_only", "provider": "Razorpay / Cashfree", "purpose": "Online memberships and client funding", "note": "This build supports verified manual bank-reference funding. Online checkout is not enabled until merchant credentials and webhook verification are implemented and tested."},
        "payouts": {"status": "manual_admin_processing", "provider": "Bank / UPI", "purpose": "Wednesday payout operations", "note": "An admin must record the real bank transfer reference before a payout is marked paid."},
        "google_oauth": {"status": "not_configured", "provider": "Google", "purpose": "Optional social login"},
        "affiliate_networks": {"status": "not_configured", "provider": "Approved partner programs", "purpose": "Only confirmed commissions can become payable"},
        "analytics": {"status": "local_database", "provider": "EARNORA", "purpose": "Live first-party metrics from database records"},
    }


# --------------------------------- auth API -----------------------------------
@app.post("/api/auth/register")
def register(payload: RegisterIn, request: FastAPIRequest):
    conn = connect()
    user_id = uid()
    try:
        conn.execute("BEGIN" if DATABASE_URL else "BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM users WHERE email=?", (payload.email.lower(),)).fetchone():
            raise HTTPException(409, "An account with this email already exists.")
        conn.execute(
            "INSERT INTO users(id,full_name,email,phone,country,role,password_hash,skills_json,languages_json) VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, payload.full_name.strip(), payload.email.lower(), payload.phone, payload.country.strip(), payload.role,
             hash_password(payload.password), json_dump([s.strip()[:50] for s in payload.skills if s.strip()]),
             json_dump([s.strip()[:50] for s in payload.languages if s.strip()])),
        )
        audit(conn, user_id, "account.created", "user", user_id, {"role": payload.role}, request.client.host if request.client else None)
        dev_link = make_verification(conn, user_id, payload.email.lower())
        conn.commit()
    except IntegrityError:
        conn.rollback()
        raise HTTPException(409, "An account with this email already exists.")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    response = JSONResponse({"ok": True, "message": "Account created. Verify your email, then complete account review and membership activation to apply for paid work.", "verification_link": dev_link})
    conn = connect()
    try:
        csrf = create_session(conn, response, user_id, request)
        conn.commit()
    finally:
        conn.close()
    response.headers["X-CSRF-Token"] = csrf
    return response


@app.post("/api/auth/login")
def login(payload: LoginIn, request: FastAPIRequest):
    ip = request.client.host if request.client else "unknown"
    check_login_rate_limit(ip)
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM users WHERE email=?", (payload.email.lower(),)).fetchone()
        if not row or not verify_password(payload.password, row["password_hash"]):
            record_login_failure(ip)
            raise HTTPException(401, "Email or password is incorrect.")
        LOGIN_ATTEMPTS.pop(ip, None)
        if row["status"] != "active":
            raise HTTPException(403, "This account is suspended. Contact support.")
        conn.execute("UPDATE users SET last_login_at=? WHERE id=?", (iso(), row["id"]))
        response = JSONResponse({"ok": True, "user": user_public(row)})
        csrf = create_session(conn, response, row["id"], request)
        conn.commit()
        response.headers["X-CSRF-Token"] = csrf
        return response
    finally:
        conn.close()


@app.post("/api/auth/logout")
def logout(request: FastAPIRequest):
    raw = request.cookies.get("earnora_session")
    conn = connect()
    try:
        if raw:
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash(raw),))
    finally:
        conn.close()
    response = JSONResponse({"ok": True})
    response.delete_cookie("earnora_session", path="/")
    response.delete_cookie("earnora_csrf", path="/")
    return response


@app.get("/api/auth/session")
def session_info(request: FastAPIRequest):
    user = current_user(request)
    user.pop("password_hash", None)
    user.pop("session_id", None)
    csrf = user.pop("csrf_token")
    user["membership"] = False
    conn = connect()
    try:
        if user["role"] == "member":
            user["membership"] = bool(conn.execute("SELECT 1 FROM subscriptions WHERE user_id=? AND status='active' AND period_end>? LIMIT 1", (user["id"], iso())).fetchone())
    finally:
        conn.close()
    response = JSONResponse({"user": user})
    response.headers["X-CSRF-Token"] = csrf
    return response


@app.post("/api/auth/verify-email")
def verify_email(payload: dict[str, str]):
    token = str(payload.get("token", ""))
    if len(token) < 20:
        raise HTTPException(422, "Verification token is invalid.")
    conn = connect()
    try:
        with transaction() as tx:
            row = tx.execute("SELECT * FROM email_verification_tokens WHERE token_hash=? AND used_at IS NULL AND expires_at>?", (token_hash(token), iso())).fetchone()
            if not row:
                raise HTTPException(400, "Verification link is invalid or expired.")
            tx.execute("UPDATE email_verification_tokens SET used_at=? WHERE id=?", (iso(), row["id"]))
            tx.execute("UPDATE users SET email_verified=1 WHERE id=?", (row["user_id"],))
            notify(tx, row["user_id"], "Email verified", "Your email address is verified. Account/KYC review and membership activation may still be required before paid work.", "success")
    finally:
        conn.close()
    return {"ok": True, "message": "Email verified successfully."}


@app.post("/api/auth/forgot-password")
def forgot_password(payload: dict[str, str]):
    email = str(payload.get("email", "")).lower().strip()
    conn = connect()
    try:
        user = conn.execute("SELECT id,email FROM users WHERE email=?", (email,)).fetchone()
        if user:
            raw = secrets.token_urlsafe(32)
            conn.execute("INSERT INTO password_reset_tokens(id,user_id,token_hash,expires_at) VALUES(?,?,?,?)",
                         (uid(), user["id"], token_hash(raw), iso(now_utc() + timedelta(minutes=30))))
            public_url = os.getenv("EARNORA_PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")
            link = f"{public_url}/?reset={raw}"
            sent = send_email(email, "Reset your EARNORA password", f"<p><a href='{link}'>Reset password</a></p><p>This link expires in 30 minutes.</p>")
            if not sent and ENVIRONMENT == "development":
                return {"ok": True, "message": "In local development, use the reset link below.", "reset_link": link}
    finally:
        conn.close()
    return {"ok": True, "message": "If this email belongs to an account, reset instructions will be sent."}


@app.post("/api/auth/reset-password")
def reset_password(payload: dict[str, str]):
    token = str(payload.get("token", ""))
    password = str(payload.get("password", ""))
    new_hash = hash_password(password)
    with transaction() as conn:
        row = conn.execute("SELECT * FROM password_reset_tokens WHERE token_hash=? AND used_at IS NULL AND expires_at>?", (token_hash(token), iso())).fetchone()
        if not row:
            raise HTTPException(400, "Password reset link is invalid or expired.")
        conn.execute("UPDATE users SET password_hash=? WHERE id=?", (new_hash, row["user_id"]))
        conn.execute("UPDATE password_reset_tokens SET used_at=? WHERE id=?", (iso(), row["id"]))
        conn.execute("DELETE FROM sessions WHERE user_id=?", (row["user_id"],))
    return {"ok": True, "message": "Password updated. Sign in again."}


# ------------------------------- member API ----------------------------------
@app.get("/api/dashboard")
def dashboard(request: FastAPIRequest):
    user = current_user(request)
    conn = connect()
    try:
        uid_ = user["id"]
        result: dict[str, Any] = {"user": {k: v for k, v in user.items() if k not in {"session_id", "csrf_token"}}, "currency": "INR"}
        result["notifications_unread"] = conn.execute("SELECT COUNT(*) n FROM notifications WHERE user_id=? AND read_at IS NULL", (uid_,)).fetchone()["n"]
        if user["role"] == "member":
            available = balance(conn, "member_payable", uid_)
            held = balance(conn, "payout_hold", uid_)
            total = conn.execute("SELECT COALESCE(SUM(credit_minor),0) n FROM ledger_entries WHERE account_code='member_payable' AND owner_user_id=?", (uid_,)).fetchone()["n"]
            paid = conn.execute("SELECT COALESCE(SUM(amount_minor),0) n FROM payout_requests WHERE member_id=? AND status='paid'", (uid_,)).fetchone()["n"]
            result["stats"] = {"available_minor": available, "pending_payout_minor": held, "lifetime_earnings_minor": total, "paid_minor": paid,
                                "active_projects": conn.execute("SELECT COUNT(*) n FROM projects WHERE selected_member_id=? AND status IN ('in_progress','submitted')", (uid_,)).fetchone()["n"],
                                "open_opportunities": conn.execute("SELECT (SELECT COUNT(*) FROM projects WHERE status='open') + (SELECT COUNT(*) FROM microtasks WHERE status='open') n").fetchone()["n"]}
            result["membership"] = conn.execute("SELECT status,period_end,amount_minor,currency FROM subscriptions WHERE user_id=? ORDER BY created_at DESC LIMIT 1", (uid_,)).fetchone()
            result["work"] = conn.execute("SELECT id,title,category,status,budget_minor,currency FROM projects WHERE selected_member_id=? ORDER BY updated_at DESC LIMIT 6", (uid_,)).fetchall()
        elif user["role"] == "client":
            result["stats"] = {"projects": conn.execute("SELECT COUNT(*) n FROM projects WHERE client_id=?", (uid_,)).fetchone()["n"],
                                "open_projects": conn.execute("SELECT COUNT(*) n FROM projects WHERE client_id=? AND status='open'", (uid_,)).fetchone()["n"],
                                "tasks": conn.execute("SELECT COUNT(*) n FROM microtasks WHERE client_id=?", (uid_,)).fetchone()["n"],
                                "funded_minor": balance(conn, "client_escrow", uid_)}
            result["projects"] = conn.execute("SELECT id,title,status,budget_minor,currency,created_at FROM projects WHERE client_id=? ORDER BY created_at DESC LIMIT 8", (uid_,)).fetchall()
        else:
            result["stats"] = admin_stats(conn)
    finally:
        conn.close()
    # Convert sqlite rows and minor amounts to JSON-friendly structures.
    if result.get("membership") is not None:
        result["membership"] = dict(result["membership"])
    for key in ("work", "projects"):
        if isinstance(result.get(key), list):
            result[key] = [dict(x) for x in result[key]]
    return result


def admin_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    def count(sql: str) -> int:
        return int(conn.execute(sql).fetchone()["n"])
    revenue = int(conn.execute("SELECT COALESCE(SUM(credit_minor),0) n FROM ledger_entries WHERE account_code='platform_revenue' OR account_code='membership_revenue'").fetchone()["n"])
    payable = int(conn.execute("SELECT COALESCE(SUM(credit_minor-debit_minor),0) n FROM ledger_entries WHERE account_code='member_payable' OR account_code='payout_hold'").fetchone()["n"])
    return {"users": count("SELECT COUNT(*) n FROM users WHERE role='member'"),
            "clients": count("SELECT COUNT(*) n FROM users WHERE role='client'"),
            "active_memberships": int(conn.execute("SELECT COUNT(*) n FROM subscriptions WHERE status='active' AND period_end > ?", (iso(),)).fetchone()["n"]),
            "open_projects": count("SELECT COUNT(*) n FROM projects WHERE status='open'"),
            "pending_funding": count("SELECT COUNT(*) n FROM funding_requests WHERE status='pending'"),
            "pending_payouts": count("SELECT COUNT(*) n FROM payout_requests WHERE status IN ('requested','approved','processing')"),
            "fraud_flags": count("SELECT COUNT(*) n FROM fraud_flags WHERE status='open'"),
            "platform_revenue_minor": revenue, "member_liability_minor": payable}


@app.get("/api/opportunities")
def opportunities(request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "member")
    conn = connect()
    try:
        projects = conn.execute("SELECT p.*,u.full_name AS client_name FROM projects p JOIN users u ON u.id=p.client_id WHERE p.status='open' ORDER BY p.created_at DESC LIMIT 100").fetchall()
        tasks = conn.execute("SELECT t.*,u.full_name AS client_name FROM microtasks t JOIN users u ON u.id=t.client_id WHERE t.status='open' AND t.approved_submissions<t.max_submissions ORDER BY t.created_at DESC LIMIT 100").fetchall()
        skills = {s.lower() for s in user.get("skills", [])}
        output_projects = []
        for p in projects:
            required = {s.lower() for s in parse_json(p["skills_json"])}
            score = int(70 + 30 * (len(skills & required) / max(1, len(required)))) if required else 70
            output_projects.append({**dict(p), "budget": from_minor(p["budget_minor"]), "match_score": min(score, 100), "kind": "project"})
        output_tasks = []
        for t in tasks:
            required = {s.lower() for s in parse_json(t["required_skills_json"])}
            score = int(70 + 30 * (len(skills & required) / max(1, len(required)))) if required else 70
            output_tasks.append({**dict(t), "reward": from_minor(t["reward_minor"]), "match_score": min(score, 100), "kind": "microtask"})
        return {"projects": output_projects, "microtasks": output_tasks}
    finally:
        conn.close()


@app.post("/api/membership/request")
def membership_request(payload: FundingIn, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "member")
    with transaction() as conn:
        existing = conn.execute("SELECT id FROM subscriptions WHERE user_id=? AND status='pending' LIMIT 1", (user["id"],)).fetchone()
        if existing:
            raise HTTPException(409, "A membership payment is already awaiting review.")
        amount = int(get_setting(conn, "membership_price_minor", "29900"))
        sub_id = uid()
        conn.execute("INSERT INTO subscriptions(id,user_id,amount_minor,currency,status,provider) VALUES(?,?,?,?, 'pending','manual')",
                     (sub_id, user["id"], amount, get_setting(conn, "membership_currency", "INR")))
        conn.execute("INSERT INTO funding_requests(id,user_id,reference_type,reference_id,amount_minor,currency,external_reference,proof_note,status) VALUES(?,?,?,?,?,?,?,?, 'pending')",
                     (uid(), user["id"], "membership", sub_id, amount, get_setting(conn, "membership_currency", "INR"), payload.external_reference, payload.proof_note))
        audit(conn, user["id"], "membership.payment_submitted", "subscription", sub_id, {"external_reference": payload.external_reference}, request.client.host if request.client else None)
        notify(conn, user["id"], "Membership payment submitted", "Your payment reference is awaiting admin verification. Membership activates only after funds are confirmed.")
    return {"ok": True, "message": "Payment reference submitted for verification. Membership is not active yet."}


@app.post("/api/projects")
def create_project(payload: ProjectIn, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "client")
    budget = limit_amount(to_minor(payload.budget))
    with transaction() as conn:
        project_id = uid()
        conn.execute("INSERT INTO projects(id,client_id,title,category,description,skills_json,country_scope,language,budget_minor,status,deadline) VALUES(?,?,?,?,?,?,?,?,?,'draft',?)",
                     (project_id, user["id"], payload.title.strip(), payload.category, payload.description.strip(), json_dump(payload.skills), payload.country_scope, payload.language, budget, payload.deadline))
        audit(conn, user["id"], "project.created", "project", project_id, {"budget_minor": budget}, request.client.host if request.client else None)
    return {"ok": True, "id": project_id, "message": "Project saved as a draft. Submit its real funding reference to publish it."}


@app.post("/api/projects/{project_id}/funding")
def request_project_funding(project_id: str, payload: FundingIn, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "client")
    with transaction() as conn:
        project = client_project_or_404(conn, project_id, user["id"])
        if project["status"] not in {"draft", "funding_pending"}:
            raise HTTPException(409, "This project cannot accept additional funding requests.")
        if conn.execute("SELECT 1 FROM funding_requests WHERE reference_type='project' AND reference_id=? AND status='pending'", (project_id,)).fetchone():
            raise HTTPException(409, "A funding request is already awaiting review.")
        conn.execute("INSERT INTO funding_requests(id,user_id,reference_type,reference_id,amount_minor,currency,external_reference,proof_note,status) VALUES(?,?,?,?,?,?,?,?, 'pending')",
                     (uid(), user["id"], "project", project_id, project["budget_minor"], project["currency"], payload.external_reference, payload.proof_note))
        conn.execute("UPDATE projects SET status='funding_pending',funding_reference=?,funding_requested_at=?,updated_at=? WHERE id=?",
                     (payload.external_reference, iso(), iso(), project_id))
        audit(conn, user["id"], "project.funding_submitted", "project", project_id, {"external_reference": payload.external_reference})
    return {"ok": True, "message": "Funding reference submitted. The project will go live only after the actual funds are verified."}


@app.post("/api/projects/{project_id}/apply")
def apply_project(project_id: str, payload: ApplyIn, request: FastAPIRequest):
    user = current_user(request)
    conn = connect()
    try:
        require_eligible_member(user, conn)
        project = conn.execute("SELECT * FROM projects WHERE id=? AND status='open'", (project_id,)).fetchone()
        if not project:
            raise HTTPException(404, "This funded project is no longer open.")
        if project["country_scope"] not in {"Worldwide", "Any country", user["country"]}:
            raise HTTPException(403, "This project is not open to your country.")
        app_id = uid()
        try:
            conn.execute("INSERT INTO project_applications(id,project_id,member_id,cover_note,status) VALUES(?,?,?,?, 'applied')",
                         (app_id, project_id, user["id"], payload.cover_note.strip()))
        except IntegrityError:
            raise HTTPException(409, "You have already applied to this project.")
        notify(conn, project["client_id"], "New project application", f"A member applied to {project['title']}.")
        audit(conn, user["id"], "project.applied", "project", project_id)
        return {"ok": True, "message": "Application submitted."}
    finally:
        conn.close()


@app.get("/api/client/projects")
def client_projects(request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "client")
    conn = connect()
    try:
        rows = conn.execute("SELECT p.*, (SELECT COUNT(*) FROM project_applications a WHERE a.project_id=p.id) AS applications FROM projects p WHERE p.client_id=? ORDER BY p.created_at DESC", (user["id"],)).fetchall()
        return [{**dict(x), "budget": from_minor(x["budget_minor"])} for x in rows]
    finally:
        conn.close()


@app.get("/api/projects/{project_id}/applications")
def project_applications(project_id: str, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "client", "admin")
    conn = connect()
    try:
        if user["role"] == "client":
            client_project_or_404(conn, project_id, user["id"])
        return [dict(x) for x in conn.execute("SELECT a.*,u.full_name,u.country,u.skills_json,u.experience_level,u.email_verified,u.verification_status FROM project_applications a JOIN users u ON u.id=a.member_id WHERE a.project_id=? ORDER BY a.created_at", (project_id,)).fetchall()]
    finally:
        conn.close()


@app.post("/api/projects/{project_id}/select/{application_id}")
def select_application(project_id: str, application_id: str, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "client")
    with transaction() as conn:
        project = client_project_or_404(conn, project_id, user["id"])
        if project["status"] != "open":
            raise HTTPException(409, "This project is not open for selection.")
        app_row = conn.execute("SELECT * FROM project_applications WHERE id=? AND project_id=? AND status='applied'", (application_id, project_id)).fetchone()
        if not app_row:
            raise HTTPException(404, "Application not found or already processed.")
        conn.execute("UPDATE project_applications SET status=CASE WHEN id=? THEN 'accepted' ELSE 'rejected' END WHERE project_id=?", (application_id, project_id))
        conn.execute("UPDATE projects SET selected_member_id=?,status='in_progress',updated_at=? WHERE id=?", (app_row["member_id"], iso(), project_id))
        notify(conn, app_row["member_id"], "You were selected", f"You were selected for {project['title']}. Submit work from your dashboard.", "success")
        audit(conn, user["id"], "project.member_selected", "project", project_id, {"member_id": app_row["member_id"]})
    return {"ok": True, "message": "Freelancer selected. Other applications were declined."}


@app.post("/api/projects/{project_id}/submit")
def submit_project(project_id: str, payload: ProjectSubmitIn, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "member")
    with transaction() as conn:
        project = conn.execute("SELECT * FROM projects WHERE id=? AND selected_member_id=? AND status='in_progress'", (project_id, user["id"])).fetchone()
        if not project:
            raise HTTPException(404, "No active assignment was found for you.")
        conn.execute("INSERT INTO project_submissions(id,project_id,member_id,submission_text,attachment_url,status) VALUES(?,?,?,?,?,'submitted')",
                     (uid(), project_id, user["id"], payload.submission_text.strip(), payload.attachment_url))
        conn.execute("UPDATE projects SET status='submitted',updated_at=? WHERE id=?", (iso(), project_id))
        notify(conn, project["client_id"], "Work submitted", f"Work for {project['title']} is ready for review.")
        audit(conn, user["id"], "project.work_submitted", "project", project_id)
    return {"ok": True, "message": "Submission sent to the client for review."}


@app.post("/api/projects/{project_id}/review")
def review_project(project_id: str, payload: ReviewIn, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "client", "admin")
    with transaction() as conn:
        project = conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        if not project or (user["role"] == "client" and project["client_id"] != user["id"]):
            raise HTTPException(404, "Project not found.")
        submission = conn.execute("SELECT * FROM project_submissions WHERE project_id=? AND status='submitted' ORDER BY submitted_at DESC LIMIT 1", (project_id,)).fetchone()
        if not submission:
            raise HTTPException(404, "There is no pending submission to review.")
        if payload.decision == "approve":
            net, fee = release_approved_work(conn, project["budget_minor"], project["currency"], project["client_id"], submission["member_id"], "project", project_id, user["id"])
            conn.execute("UPDATE project_submissions SET status='approved',reviewer_note=?,reviewed_at=? WHERE id=?", (payload.note, iso(), submission["id"]))
            conn.execute("UPDATE projects SET status='completed',updated_at=? WHERE id=?", (iso(), project_id))
            notify(conn, submission["member_id"], "Work approved — earnings credited", f"Your net earning of {project['currency']} {from_minor(net)} is now in your available balance after platform fee.", "success")
            audit(conn, user["id"], "project.approved_and_paid", "project", project_id, {"net_minor": net, "fee_minor": fee})
        else:
            conn.execute("UPDATE project_submissions SET status='rejected',reviewer_note=?,reviewed_at=? WHERE id=?", (payload.note or "Please revise and resubmit.", iso(), submission["id"]))
            conn.execute("UPDATE projects SET status='in_progress',updated_at=? WHERE id=?", (iso(), project_id))
            notify(conn, submission["member_id"], "Revision requested", payload.note or "The client requested a revision.", "warning")
            audit(conn, user["id"], "project.revision_requested", "project", project_id)
    return {"ok": True, "message": "Work approved and ledger updated." if payload.decision == "approve" else "Revision requested. No earnings were credited."}


@app.post("/api/microtasks")
def create_microtask(payload: MicrotaskIn, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "client")
    reward = to_minor(payload.reward)
    total = reward * payload.max_submissions
    limit_amount(total)
    with transaction() as conn:
        task_id = uid()
        conn.execute("INSERT INTO microtasks(id,client_id,title,category,instructions,quality_rules,required_skills_json,reward_minor,max_submissions,status) VALUES(?,?,?,?,?,?,?,?,?,'funding_pending')",
                     (task_id, user["id"], payload.title, payload.category, payload.instructions, payload.quality_rules, json_dump(payload.required_skills), reward, payload.max_submissions))
        audit(conn, user["id"], "microtask.created", "microtask", task_id, {"budget_minor": total})
    return {"ok": True, "id": task_id, "required_funding": from_minor(total), "message": "Microtask created. Submit full budget funding before it can be listed."}


@app.post("/api/microtasks/{task_id}/funding")
def request_task_funding(task_id: str, payload: FundingIn, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "client")
    with transaction() as conn:
        task = conn.execute("SELECT * FROM microtasks WHERE id=? AND client_id=?", (task_id, user["id"])).fetchone()
        if not task:
            raise HTTPException(404, "Microtask not found.")
        if task["status"] != "funding_pending":
            raise HTTPException(409, "This microtask cannot accept funding now.")
        if conn.execute("SELECT 1 FROM funding_requests WHERE reference_type='microtask' AND reference_id=? AND status='pending'", (task_id,)).fetchone():
            raise HTTPException(409, "A funding request is already awaiting review.")
        total = task["reward_minor"] * task["max_submissions"]
        conn.execute("INSERT INTO funding_requests(id,user_id,reference_type,reference_id,amount_minor,currency,external_reference,proof_note,status) VALUES(?,?,?,?,?,?,?,?, 'pending')",
                     (uid(), user["id"], "microtask", task_id, total, task["currency"], payload.external_reference, payload.proof_note))
        conn.execute("UPDATE microtasks SET funding_reference=?,updated_at=? WHERE id=?", (payload.external_reference, iso(), task_id))
    return {"ok": True, "message": "Funding reference submitted for human verification."}


@app.post("/api/microtasks/{task_id}/submit")
def submit_task(task_id: str, payload: TaskSubmitIn, request: FastAPIRequest):
    user = current_user(request)
    conn = connect()
    try:
        require_eligible_member(user, conn)
        task = conn.execute("SELECT * FROM microtasks WHERE id=? AND status='open' AND approved_submissions<max_submissions", (task_id,)).fetchone()
        if not task:
            raise HTTPException(404, "This funded microtask is not available.")
        if task["client_id"] == user["id"]:
            raise HTTPException(403, "You cannot complete your own task.")
        try:
            conn.execute("INSERT INTO task_submissions(id,task_id,member_id,response_text,evidence_url,status) VALUES(?,?,?,?,?,'submitted')",
                         (uid(), task_id, user["id"], payload.response_text.strip(), payload.evidence_url))
        except IntegrityError:
            raise HTTPException(409, "You have already submitted this microtask.")
        notify(conn, task["client_id"], "Microtask submitted", f"A member submitted work for {task['title']}.")
        audit(conn, user["id"], "microtask.submitted", "microtask", task_id)
        return {"ok": True, "message": "Task submitted for review. Earnings are pending until approved."}
    finally:
        conn.close()


@app.get("/api/client/microtasks")
def client_microtasks(request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "client")
    conn = connect()
    try:
        rows = conn.execute("SELECT t.*,(SELECT COUNT(*) FROM task_submissions s WHERE s.task_id=t.id AND s.status='submitted') pending_submissions FROM microtasks t WHERE client_id=? ORDER BY created_at DESC", (user["id"],)).fetchall()
        return [{**dict(x), "reward": from_minor(x["reward_minor"]), "total_budget": from_minor(x["reward_minor"] * x["max_submissions"])} for x in rows]
    finally:
        conn.close()


@app.get("/api/microtasks/{task_id}/submissions")
def task_submissions(task_id: str, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "client", "admin")
    conn = connect()
    try:
        task = conn.execute("SELECT * FROM microtasks WHERE id=?", (task_id,)).fetchone()
        if not task or (user["role"] == "client" and task["client_id"] != user["id"]):
            raise HTTPException(404, "Microtask not found.")
        return [dict(x) for x in conn.execute("SELECT s.*,u.full_name,u.country,u.email FROM task_submissions s JOIN users u ON u.id=s.member_id WHERE s.task_id=? ORDER BY s.submitted_at", (task_id,)).fetchall()]
    finally:
        conn.close()


@app.post("/api/microtasks/{task_id}/review/{submission_id}")
def review_task(task_id: str, submission_id: str, payload: ReviewIn, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "client", "admin")
    with transaction() as conn:
        task = conn.execute("SELECT * FROM microtasks WHERE id=?", (task_id,)).fetchone()
        if not task or (user["role"] == "client" and task["client_id"] != user["id"]):
            raise HTTPException(404, "Microtask not found.")
        sub = conn.execute("SELECT * FROM task_submissions WHERE id=? AND task_id=? AND status='submitted'", (submission_id, task_id)).fetchone()
        if not sub:
            raise HTTPException(404, "Pending task submission not found.")
        if payload.decision == "approve":
            net, fee = release_approved_work(conn, task["reward_minor"], task["currency"], task["client_id"], sub["member_id"], "microtask", f"{task_id}:{submission_id}", user["id"], escrow_reference_id=task_id)
            conn.execute("UPDATE task_submissions SET status='approved',reviewer_note=?,reviewed_at=? WHERE id=?", (payload.note, iso(), submission_id))
            conn.execute("UPDATE microtasks SET approved_submissions=approved_submissions+1,updated_at=? WHERE id=?", (iso(), task_id))
            conn.execute("UPDATE microtasks SET status='closed' WHERE id=? AND approved_submissions>=max_submissions", (task_id,))
            notify(conn, sub["member_id"], "Microtask approved — earnings credited", f"{task['currency']} {from_minor(net)} credited after platform fee.", "success")
            audit(conn, user["id"], "microtask.approved_and_paid", "microtask", task_id, {"net_minor": net, "fee_minor": fee})
        else:
            new_status = "flagged" if payload.decision == "flag" else "rejected"
            conn.execute("UPDATE task_submissions SET status=?,reviewer_note=?,reviewed_at=? WHERE id=?", (new_status, payload.note, iso(), submission_id))
            if payload.decision == "flag":
                conn.execute("INSERT INTO fraud_flags(id,user_id,reference_type,reference_id,reason,severity) VALUES(?,?,?,?,?,'medium')",
                             (uid(), sub["member_id"], "task_submission", submission_id, payload.note or "Submission flagged for review"))
            notify(conn, sub["member_id"], "Task submission reviewed", "Your submission was not approved. No earnings were credited.", "warning")
            audit(conn, user["id"], f"microtask.{new_status}", "microtask", task_id)
    return {"ok": True, "message": "Task reviewed. Approved work was posted to the immutable ledger." if payload.decision == "approve" else "Submission rejected or flagged. No earnings were credited."}


@app.get("/api/wallet")
def wallet(request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "member")
    conn = connect()
    try:
        rows = conn.execute("SELECT e.*,t.memo,t.reference_type,t.reference_id FROM ledger_entries e JOIN ledger_transactions t ON t.id=e.transaction_id WHERE e.owner_user_id=? ORDER BY e.created_at DESC LIMIT 100", (user["id"],)).fetchall()
        available = balance(conn, "member_payable", user["id"])
        held = balance(conn, "payout_hold", user["id"])
        total_earned = conn.execute("SELECT COALESCE(SUM(credit_minor),0) n FROM ledger_entries WHERE owner_user_id=? AND account_code='member_payable'", (user["id"],)).fetchone()["n"]
        payout_rows = conn.execute("SELECT * FROM payout_requests WHERE member_id=? ORDER BY created_at DESC LIMIT 30", (user["id"],)).fetchall()
        return {"available_minor": available, "held_minor": held, "lifetime_earned_minor": total_earned,
                "transactions": [dict(x) for x in rows], "payouts": [dict(x) for x in payout_rows],
                "minimum_withdrawal_minor": int(get_setting(conn, "minimum_withdrawal_minor", "50000"))}
    finally:
        conn.close()


@app.post("/api/payouts")
def create_payout(payload: PayoutIn, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "member")
    amount = to_minor(payload.amount)
    with transaction() as conn:
        fresh_user = conn.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
        if not fresh_user["email_verified"] or fresh_user["verification_status"] != "verified":
            raise HTTPException(403, "Verified email and account review are required before requesting a payout.")
        minimum = int(get_setting(conn, "minimum_withdrawal_minor", "50000"))
        if amount < minimum:
            raise HTTPException(422, f"Minimum withdrawal is {from_minor(minimum)} INR.")
        available = balance(conn, "member_payable", user["id"])
        if available < amount:
            raise HTTPException(409, "Your withdrawable balance is insufficient.")
        payout_id = uid()
        conn.execute("INSERT INTO payout_requests(id,member_id,amount_minor,currency,method,destination_label,status) VALUES(?,?,?,?,?,?,'requested')",
                     (payout_id, user["id"], amount, "INR", payload.method, payload.destination_label))
        ledger_post(conn, f"payout-hold:{payout_id}", "payout", payout_id, "Reserve balance for payout request", [
            {"account_code": "member_payable", "owner_user_id": user["id"], "currency": "INR", "debit_minor": amount},
            {"account_code": "payout_hold", "owner_user_id": user["id"], "currency": "INR", "credit_minor": amount},
        ], user["id"])
        notify(conn, user["id"], "Payout request received", "Your request is queued for verification. It is not paid until a real transfer is confirmed.")
        audit(conn, user["id"], "payout.requested", "payout", payout_id, {"amount_minor": amount})
    return {"ok": True, "message": "Payout request created. It is reserved, not yet paid."}


# ------------------------------- client/admin -------------------------------
@app.get("/api/admin/overview")
def admin_overview(request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "admin")
    conn = connect()
    try:
        return {"stats": admin_stats(conn),
                "funding": [dict(x) for x in conn.execute("SELECT f.*,u.full_name,u.email FROM funding_requests f JOIN users u ON u.id=f.user_id WHERE f.status='pending' ORDER BY f.created_at",).fetchall()],
                "payouts": [dict(x) for x in conn.execute("SELECT p.*,u.full_name,u.email FROM payout_requests p JOIN users u ON u.id=p.member_id WHERE p.status IN ('requested','approved','processing','failed') ORDER BY p.created_at",).fetchall()],
                "users": [user_public(x) for x in conn.execute("SELECT * FROM users ORDER BY created_at DESC LIMIT 100").fetchall()],
                "fraud": [dict(x) for x in conn.execute("SELECT f.*,u.full_name,u.email FROM fraud_flags f LEFT JOIN users u ON u.id=f.user_id WHERE f.status='open' ORDER BY f.created_at DESC",).fetchall()]}
    finally:
        conn.close()


@app.post("/api/admin/funding/{funding_id}/review")
def review_funding(funding_id: str, payload: AdminFundingReviewIn, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "admin")
    if payload.decision not in {"confirm", "reject"}:
        raise HTTPException(422, "Decision must be confirm or reject.")
    with transaction() as conn:
        fund = conn.execute("SELECT * FROM funding_requests WHERE id=? AND status='pending'", (funding_id,)).fetchone()
        if not fund:
            raise HTTPException(404, "Pending funding request not found.")
        if payload.decision == "reject":
            conn.execute("UPDATE funding_requests SET status='rejected',reviewed_by=?,reviewed_at=? WHERE id=?", (user["id"], iso(), funding_id))
            if fund["reference_type"] == "project":
                conn.execute("UPDATE projects SET status='draft',updated_at=? WHERE id=?", (iso(), fund["reference_id"]))
            elif fund["reference_type"] == "microtask":
                conn.execute("UPDATE microtasks SET status='cancelled',updated_at=? WHERE id=?", (iso(), fund["reference_id"]))
            elif fund["reference_type"] == "membership":
                conn.execute("UPDATE subscriptions SET status='rejected',updated_at=? WHERE id=?", (iso(), fund["reference_id"]))
            notify(conn, fund["user_id"], "Funding reference not accepted", payload.note or "The payment could not be verified. Contact support.", "warning")
        else:
            if fund["reference_type"] == "membership":
                sub = conn.execute("SELECT * FROM subscriptions WHERE id=? AND user_id=?", (fund["reference_id"], fund["user_id"])).fetchone()
                if not sub:
                    raise HTTPException(409, "Membership record was not found.")
                ledger_post(conn, f"membership:{sub['id']}", "membership", sub["id"], "Confirmed membership subscription", [
                    {"account_code": "cash_clearing", "currency": fund["currency"], "debit_minor": fund["amount_minor"]},
                    {"account_code": "membership_revenue", "currency": fund["currency"], "credit_minor": fund["amount_minor"]},
                ], user["id"])
                start = now_utc()
                end = start + timedelta(days=int(get_setting(conn, "membership_period_days", "30")))
                conn.execute("UPDATE subscriptions SET status='active',period_start=?,period_end=?,external_reference=?,updated_at=? WHERE id=?",
                             (iso(start), iso(end), fund["external_reference"], iso(), sub["id"]))
                notify(conn, fund["user_id"], "Membership activated", "Your ₹299 Standard membership is active.", "success")
            elif fund["reference_type"] == "project":
                project = conn.execute("SELECT * FROM projects WHERE id=? AND client_id=?", (fund["reference_id"], fund["user_id"])).fetchone()
                if not project or project["budget_minor"] != fund["amount_minor"]:
                    raise HTTPException(409, "Project funding amount does not match the project budget.")
                ledger_post(conn, f"fund-project:{project['id']}", "project", project["id"], "Client project funding confirmed", [
                    {"account_code": "cash_clearing", "currency": fund["currency"], "debit_minor": fund["amount_minor"]},
                    {"account_code": "client_escrow", "owner_user_id": fund["user_id"], "currency": fund["currency"], "credit_minor": fund["amount_minor"]},
                ], user["id"])
                conn.execute("UPDATE projects SET funded_minor=?,status='open',updated_at=? WHERE id=?", (fund["amount_minor"], iso(), project["id"]))
                notify(conn, fund["user_id"], "Project funding verified", f"{project['title']} is now live in the marketplace.", "success")
            elif fund["reference_type"] == "microtask":
                task = conn.execute("SELECT * FROM microtasks WHERE id=? AND client_id=?", (fund["reference_id"], fund["user_id"])).fetchone()
                total = task["reward_minor"] * task["max_submissions"] if task else 0
                if not task or total != fund["amount_minor"]:
                    raise HTTPException(409, "Microtask funding amount does not match its budget.")
                ledger_post(conn, f"fund-task:{task['id']}", "microtask", task["id"], "Client microtask budget confirmed", [
                    {"account_code": "cash_clearing", "currency": fund["currency"], "debit_minor": fund["amount_minor"]},
                    {"account_code": "client_escrow", "owner_user_id": fund["user_id"], "currency": fund["currency"], "credit_minor": fund["amount_minor"]},
                ], user["id"])
                conn.execute("UPDATE microtasks SET funded_minor=?,status='open',updated_at=? WHERE id=?", (fund["amount_minor"], iso(), task["id"]))
                notify(conn, fund["user_id"], "Microtask budget verified", f"{task['title']} is now live.", "success")
            conn.execute("UPDATE funding_requests SET status='confirmed',reviewed_by=?,reviewed_at=? WHERE id=?", (user["id"], iso(), funding_id))
        audit(conn, user["id"], f"funding.{payload.decision}", "funding_request", funding_id, {"note": payload.note})
    return {"ok": True, "message": "Funding request confirmed." if payload.decision == "confirm" else "Funding request rejected."}


@app.post("/api/admin/payouts/{payout_id}/review")
def admin_review_payout(payout_id: str, payload: AdminPayoutIn, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "admin")
    if payload.decision not in {"approve", "paid", "fail", "reject"}:
        raise HTTPException(422, "Decision must be approve, paid, fail, or reject.")
    with transaction() as conn:
        payout = conn.execute("SELECT * FROM payout_requests WHERE id=?", (payout_id,)).fetchone()
        if not payout:
            raise HTTPException(404, "Payout request not found.")
        if payload.decision == "approve":
            if payout["status"] != "requested":
                raise HTTPException(409, "Payout is not awaiting approval.")
            conn.execute("UPDATE payout_requests SET status='approved',admin_note=?,updated_at=? WHERE id=?", (payload.note, iso(), payout_id))
            notify(conn, payout["member_id"], "Payout approved", "Your payout is approved and awaiting bank processing.", "success")
        elif payload.decision == "paid":
            if payout["status"] not in {"approved", "processing"} or not payload.external_reference:
                raise HTTPException(409, "A real transfer reference is required before marking a payout paid.")
            ledger_post(conn, f"payout-paid:{payout_id}", "payout", payout_id, "Payout transfer confirmed by administrator", [
                {"account_code": "payout_hold", "owner_user_id": payout["member_id"], "currency": payout["currency"], "debit_minor": payout["amount_minor"]},
                {"account_code": "cash_clearing", "currency": payout["currency"], "credit_minor": payout["amount_minor"]},
            ], user["id"])
            conn.execute("UPDATE payout_requests SET status='paid',external_reference=?,admin_note=?,updated_at=? WHERE id=?",
                         (payload.external_reference, payload.note, iso(), payout_id))
            notify(conn, payout["member_id"], "Payout sent", "Your payout has been marked paid after the transfer reference was recorded.", "success")
        elif payload.decision in {"fail", "reject"}:
            if payout["status"] not in {"requested", "approved", "processing"}:
                raise HTTPException(409, "Payout is not eligible for failure or rejection.")
            ledger_post(conn, f"payout-release:{payout_id}", "payout", payout_id, "Release payout hold after failed or rejected payout", [
                {"account_code": "payout_hold", "owner_user_id": payout["member_id"], "currency": payout["currency"], "debit_minor": payout["amount_minor"]},
                {"account_code": "member_payable", "owner_user_id": payout["member_id"], "currency": payout["currency"], "credit_minor": payout["amount_minor"]},
            ], user["id"])
            new_status = "failed" if payload.decision == "fail" else "rejected"
            conn.execute("UPDATE payout_requests SET status=?,admin_note=?,updated_at=? WHERE id=?", (new_status, payload.note, iso(), payout_id))
            notify(conn, payout["member_id"], "Payout not completed", payload.note or "Your payout was not completed. The funds have been returned to your available balance.", "warning")
        audit(conn, user["id"], f"payout.{payload.decision}", "payout", payout_id, {"external_reference": payload.external_reference, "note": payload.note})
    return {"ok": True, "message": f"Payout updated: {payload.decision}."}


@app.get("/api/admin/users")
def admin_users(request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "admin")
    conn = connect()
    try:
        return [user_public(x) for x in conn.execute("SELECT * FROM users ORDER BY created_at DESC LIMIT 500").fetchall()]
    finally:
        conn.close()


@app.patch("/api/admin/users/{target_id}")
def admin_update_user(target_id: str, payload: AdminUserUpdateIn, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "admin")
    with transaction() as conn:
        target = conn.execute("SELECT * FROM users WHERE id=?", (target_id,)).fetchone()
        if not target:
            raise HTTPException(404, "User not found.")
        if target["role"] == "admin" and payload.status == "suspended":
            raise HTTPException(403, "Admin accounts cannot be suspended from this screen.")
        if payload.verification_status and payload.verification_status not in {"pending", "verified", "rejected"}:
            raise HTTPException(422, "Invalid verification status.")
        if payload.status and payload.status not in {"active", "suspended"}:
            raise HTTPException(422, "Invalid account status.")
        if payload.email_verified is not None:
            if payload.email_verified:
                conn.execute("UPDATE users SET email_verified=1 WHERE id=?", (target_id,))
                notify(conn, target_id, "Email marked verified", "An administrator manually confirmed your email using an external verification process.", "success")
            else:
                conn.execute("UPDATE users SET email_verified=0 WHERE id=?", (target_id,))
        if payload.verification_status:
            conn.execute("UPDATE users SET verification_status=? WHERE id=?", (payload.verification_status, target_id))
            if payload.verification_status == "verified":
                notify(conn, target_id, "Account verified", "Your account review is complete. Check your membership status before applying for work.", "success")
        if payload.status:
            conn.execute("UPDATE users SET status=? WHERE id=?", (payload.status, target_id))
            if payload.status == "suspended":
                conn.execute("DELETE FROM sessions WHERE user_id=?", (target_id,))
        audit(conn, user["id"], "user.updated", "user", target_id, payload.model_dump(exclude_none=True))
    return {"ok": True, "message": "User updated."}


@app.get("/api/admin/analytics")
def admin_analytics(request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "admin")
    conn = connect()
    try:
        ledger = [dict(x) for x in conn.execute("SELECT account_code,currency,SUM(debit_minor) debit_minor,SUM(credit_minor) credit_minor FROM ledger_entries GROUP BY account_code,currency ORDER BY account_code").fetchall()]
        daily = [dict(x) for x in conn.execute("SELECT substr(created_at,1,10) day, COUNT(*) events FROM audit_logs GROUP BY day ORDER BY day DESC LIMIT 30").fetchall()]
        statuses = [dict(x) for x in conn.execute("SELECT status,COUNT(*) count FROM projects GROUP BY status").fetchall()]
        return {"ledger_totals": ledger, "daily_activity": daily, "project_statuses": statuses, "integrity": {"unbalanced_transactions": conn.execute("SELECT COUNT(*) n FROM (SELECT transaction_id,SUM(debit_minor) d,SUM(credit_minor) c FROM ledger_entries GROUP BY transaction_id HAVING d<>c)").fetchone()["n"]}}
    finally:
        conn.close()


@app.get("/api/admin/settings")
def admin_settings(request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "admin")
    conn = connect()
    try:
        return {x["key"]: x["value"] for x in conn.execute("SELECT key,value FROM platform_settings").fetchall()}
    finally:
        conn.close()


@app.put("/api/admin/settings")
def update_settings(payload: SettingsIn, request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "admin")
    values = payload.model_dump(exclude_none=True)
    if "platform_commission_percent" in values:
        pct = Decimal(values["platform_commission_percent"])
        if pct < 0 or pct > 40:
            raise HTTPException(422, "Platform commission must be between 0 and 40 percent.")
        values["platform_commission_percent"] = str(pct)
    if "minimum_withdrawal_minor" in values and values["minimum_withdrawal_minor"] < 1:
        raise HTTPException(422, "Minimum withdrawal must be positive.")
    if "payout_day" in values and values["payout_day"] not in {"Monday","Tuesday","Wednesday","Thursday","Friday"}:
        raise HTTPException(422, "Choose a weekday from Monday to Friday.")
    if "maintenance_mode" in values:
        values["maintenance_mode"] = "true" if values["maintenance_mode"] else "false"
    with transaction() as conn:
        mapping = {"platform_commission_percent":"platform_commission_percent", "minimum_withdrawal_minor":"minimum_withdrawal_minor", "funding_instructions":"funding_instructions", "payout_day":"payout_day", "maintenance_mode":"maintenance_mode"}
        for key, value in values.items():
            conn.execute("INSERT INTO platform_settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at", (mapping[key], str(value), iso()))
        audit(conn, user["id"], "settings.updated", "settings", "platform", values)
    return {"ok": True, "message": "Platform settings saved."}


# ------------------------- support / notification API ------------------------
@app.get("/api/notifications")
def notifications(request: FastAPIRequest):
    user = current_user(request)
    conn = connect()
    try:
        return [dict(x) for x in conn.execute("SELECT * FROM notifications WHERE user_id=? ORDER BY created_at DESC LIMIT 50", (user["id"],)).fetchall()]
    finally:
        conn.close()


@app.post("/api/notifications/read-all")
def read_notifications(request: FastAPIRequest):
    user = current_user(request)
    with transaction() as conn:
        conn.execute("UPDATE notifications SET read_at=? WHERE user_id=? AND read_at IS NULL", (iso(), user["id"]))
    return {"ok": True}


@app.post("/api/support")
def create_ticket(payload: TicketIn, request: FastAPIRequest):
    user = current_user(request)
    with transaction() as conn:
        ticket_id = uid()
        conn.execute("INSERT INTO support_tickets(id,user_id,subject,message) VALUES(?,?,?,?)", (ticket_id, user["id"], payload.subject, payload.message))
        notify(conn, user["id"], "Support ticket created", f"Your support ticket {ticket_id[:8]} has been received.")
        audit(conn, user["id"], "support.ticket_created", "support_ticket", ticket_id)
    return {"ok": True, "id": ticket_id, "message": "Support ticket created."}


@app.get("/api/support")
def list_tickets(request: FastAPIRequest):
    user = current_user(request)
    conn = connect()
    try:
        if user["role"] == "admin":
            rows = conn.execute("SELECT t.*,u.full_name,u.email FROM support_tickets t JOIN users u ON u.id=t.user_id ORDER BY t.created_at DESC LIMIT 100").fetchall()
        else:
            rows = conn.execute("SELECT * FROM support_tickets WHERE user_id=? ORDER BY created_at DESC", (user["id"],)).fetchall()
        return [dict(x) for x in rows]
    finally:
        conn.close()


@app.get("/api/admin/audit")
def admin_audit(request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "admin")
    conn = connect()
    try:
        return [dict(x) for x in conn.execute("SELECT a.*,u.full_name AS actor_name FROM audit_logs a LEFT JOIN users u ON u.id=a.actor_user_id ORDER BY a.created_at DESC LIMIT 200").fetchall()]
    finally:
        conn.close()


# ----------------------------- external webhooks -----------------------------
@app.post("/api/webhooks/razorpay")
async def razorpay_webhook(request: FastAPIRequest):
    secret = os.getenv("RAZORPAY_WEBHOOK_SECRET", "")
    if not secret:
        raise HTTPException(503, "Razorpay webhook is not configured.")
    raw = await request.body()
    signature = request.headers.get("x-razorpay-signature", "")
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(401, "Webhook signature validation failed.")
    payload = json.loads(raw.decode("utf-8"))
    event_id = request.headers.get("x-razorpay-event-id") or payload.get("event_id")
    if not event_id:
        raise HTTPException(400, "Webhook event ID is required for idempotency.")
    with transaction() as conn:
        try:
            conn.execute("INSERT INTO idempotency_events(provider,event_id) VALUES('razorpay',?)", (event_id,))
        except IntegrityError:
            return {"ok": True, "duplicate": True}
        # Deliberately do not auto-credit funds based on a generic payment payload.
        # A project/subscription-specific order mapping must be created and reconciled first.
        audit(conn, None, "webhook.received", "razorpay_event", str(event_id), {"event": payload.get("event", "unknown")})
    return {"ok": True, "received": True, "note": "Signature verified and event recorded; no wallet credit is made without a matched order and reconciliation."}


# ------------------------------- error handler -------------------------------
@app.exception_handler(DatabaseError)
async def database_error_handler(request: FastAPIRequest, exc: DatabaseError):
    return JSONResponse(status_code=500, content={"detail": "A database operation failed. No payment or payout was marked successful."})

@app.get("/api/member/work")
def member_work(request: FastAPIRequest):
    user = current_user(request)
    require_role(user, "member")
    conn = connect()
    try:
        projects = [dict(x) for x in conn.execute("SELECT p.id,p.title,p.category,p.description,p.status,p.budget_minor,p.currency,p.deadline,p.updated_at,ps.status AS submission_status,ps.submission_text,ps.reviewer_note FROM projects p LEFT JOIN project_submissions ps ON ps.project_id=p.id AND ps.member_id=? WHERE p.selected_member_id=? ORDER BY p.updated_at DESC", (user["id"], user["id"])).fetchall()]
        tasks = [dict(x) for x in conn.execute("SELECT s.id AS submission_id,s.status AS submission_status,s.response_text,s.reviewer_note,s.submitted_at,t.id AS task_id,t.title,t.category,t.reward_minor,t.currency FROM task_submissions s JOIN microtasks t ON t.id=s.task_id WHERE s.member_id=? ORDER BY s.submitted_at DESC", (user["id"],)).fetchall()]
        for x in projects:
            x["budget"] = from_minor(x["budget_minor"])
        for x in tasks:
            x["reward"] = from_minor(x["reward_minor"])
        return {"projects": projects, "microtasks": tasks}
    finally:
        conn.close()
