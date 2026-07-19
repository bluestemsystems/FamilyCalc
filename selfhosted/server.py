#!/usr/bin/env python3
"""
Family Calculator backend — self-hosted sync server (FastAPI).

Two modes, selected by the MULTIUSER env var:

  OPEN MODE   (MULTIUSER unset)   — single shared data.json, no login. This is the
                                    zero-setup desktop build / single-family behavior.
  MULTI-USER  (MULTIUSER=true)    — session auth (bcrypt + httpOnly cookie, plus a
                                    localStorage Bearer token for iOS), per-user data
                                    files, roles (member/parent/admin), and a /admin
                                    panel. Admin is a USER ROLE — there is no separate
                                    admin password. Cross-account viewing: parents (and
                                    admins) can read members read-only; a member can see
                                    a parent's Family Details if that parent opts in.

Roles: member < parent < admin. Parent adds read-only viewing of members; admin adds
user management (/admin). Bootstrap a fresh store with INITIAL_ADMIN_USER/PASSWORD.

Endpoints:
  GET  /              -> the app (index.html)
  GET  /admin         -> the admin panel (multi-user)
  GET  /api/me        -> {auth:false} in open mode; {auth:true,username,role} or 401
  POST /api/login | /api/logout   -> session (multi-user)
  GET/POST /api/data              -> this user's data (shared file in open mode)
  GET  /api/members               -> parent/admin: list accounts
  GET  /api/member-data/{name}    -> parent/admin: a member's Family Details (read-only)
  GET  /api/main-family           -> any member: a sharing parent's Family Details
  GET/POST /api/admin/users ...   -> admin-role users only (list/add/set-role/delete)
  GET  /<asset>                   -> whitelisted static files next to this script

Data lives in DATA_DIR (default /app/data; mount a volume). Open mode uses data.json;
multi-user uses data_{username}.json + users.json ({username: {hash, role}}).

Setup (multi-user):  pip install fastapi "uvicorn[standard]" bcrypt
                     MULTIUSER=true INITIAL_ADMIN_USER=you INITIAL_ADMIN_PASSWORD=... \
                       uvicorn server:app --host 0.0.0.0 --port 8765

Original app + UI/financial logic by Bluestem Systems. The session-auth / multi-user
backend is adapted, with thanks, from Nate's self-hosted fork (nn04).
"""

import json
import os
import secrets
import smtplib
import ssl
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

from fastapi import Cookie, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

try:
    import bcrypt
except ImportError:  # bcrypt is only required for multi-user mode
    bcrypt = None

# ── Paths / config ────────────────────────────────────────────────────────────

APP_DIR    = Path(__file__).resolve().parent
HTML_FILE  = APP_DIR / "index.html"
ADMIN_FILE = APP_DIR / "admin.html"
DATA_DIR   = Path(os.environ.get("DATA_DIR", "/app/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

USERS_FILE  = DATA_DIR / "users.json"
SHARED_FILE = DATA_DIR / "data.json"       # open mode: one shared family projection

def _truthy(v: str) -> bool:
    return v.lower() in ("1", "true", "yes")

# Multi-user mode (per-user login + admin-managed accounts). Enabled explicitly
# with MULTIUSER=true. (A legacy ADMIN_PASSWORD also implies it, for old configs.)
AUTH_ENABLED = _truthy(os.environ.get("MULTIUSER", "")) or bool(os.environ.get("ADMIN_PASSWORD", ""))
# Send the Secure cookie flag when the browser reaches us over HTTPS directly
# (e.g. Tailscale serve). Behind a proxy that terminates TLS, leave it unset.
COOKIE_SECURE = _truthy(os.environ.get("COOKIE_SECURE", "false"))
# Bootstrap: on a fresh (empty) user store, seed one admin account so a new
# deployment isn't locked out. Inert once any user exists.
INITIAL_ADMIN_USER = os.environ.get("INITIAL_ADMIN_USER", "").strip().lower()
INITIAL_ADMIN_PASSWORD = os.environ.get("INITIAL_ADMIN_PASSWORD", "")
# Password-reset request emails (optional). For Gmail, use an App Password in
# SMTP_PASSWORD. If unset, reset requests are still recorded for the admin to see.
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_TO = os.environ.get("SMTP_TO", "") or SMTP_USER
APP_URL = os.environ.get("APP_URL", "").rstrip("/")
EMAIL_ENABLED = bool(SMTP_USER and SMTP_PASSWORD and SMTP_TO)

app = FastAPI(title="Family Calculator")

NO_CACHE = {"Cache-Control": "no-store"}

# In-memory session store. Sessions do not survive a restart — users simply log
# in again after a redeploy (fine for a household; persist here later if wanted).
user_sessions: dict[str, str] = {}   # token -> username

# ── Helpers ───────────────────────────────────────────────────────────────────

def atomic_write(path: Path, text: str):
    """Write text to path via a temp file + os.replace so a crash never leaves a
    half-written file."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def read_json(path: Path):
    """Return parsed JSON at path, or None if missing/corrupt/unreadable."""
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None


def load_users() -> dict:
    return read_json(USERS_FILE) or {}


def save_users(users: dict):
    atomic_write(USERS_FILE, json.dumps(users, indent=2))


def user_data_file(username: str) -> Path:
    return DATA_DIR / f"data_{username}.json"


RESET_FILE = DATA_DIR / "reset_requests.json"
_reset_last: dict[str, float] = {}   # username -> last reset-request time (rate limit)


def send_reset_email(username: str) -> bool:
    """Email the admin that a user asked for a password reset. No-op if SMTP unset."""
    if not EMAIL_ENABLED:
        return False
    body = f"{username} requested a password reset for Family Calculator.\n\n"
    body += (f"Reset it here: {APP_URL}/admin\n" if APP_URL
             else "Reset it in the app: Settings -> Manage users (or /admin).\n")
    msg = EmailMessage()
    msg["Subject"] = f"Family Calculator: password reset requested — {username}"
    msg["From"] = SMTP_USER
    msg["To"] = SMTP_TO
    msg.set_content(body)
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(SMTP_USER, SMTP_PASSWORD)
            s.send_message(msg)
        return True
    except Exception:
        return False


# users.json entries are either the legacy bare bcrypt-hash string or the newer
# {"hash": ..., "role": "member"|"parent"} object. These read both formats.
def user_record(username: str, users: dict | None = None) -> dict | None:
    users = users if users is not None else load_users()
    rec = users.get(username)
    if rec is None:
        return None
    if isinstance(rec, str):
        return {"hash": rec, "role": "member"}
    return {"hash": rec.get("hash", ""), "role": rec.get("role", "member")}


def user_hash(username: str, users: dict | None = None) -> str | None:
    rec = user_record(username, users)
    return rec["hash"] if rec else None


def user_role(username: str, users: dict | None = None) -> str | None:
    rec = user_record(username, users)
    return rec["role"] if rec else None


def bearer_token(authorization: str | None) -> str | None:
    """Pull the token out of an `Authorization: Bearer <token>` header. Used so
    iOS home-screen (standalone) web apps can authenticate via a localStorage
    token — their web view does not reliably persist/send session cookies."""
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def require_user(session_token: str | None) -> str:
    if not session_token or session_token not in user_sessions:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user_sessions[session_token]


def require_admin(session_token: str | None) -> str:
    """Admin actions require a logged-in user whose role is 'admin'."""
    username = require_user(session_token)
    if user_role(username) != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return username


def require_parent(session_token: str | None) -> str:
    """Cross-account viewing: parent or admin (admin implies parent)."""
    username = require_user(session_token)
    if user_role(username) not in ("parent", "admin"):
        raise HTTPException(status_code=403, detail="Parent access required")
    return username


def seed_initial_admin():
    """On a fresh, empty user store, create one admin from INITIAL_ADMIN_* env so a
    new multi-user deployment isn't locked out. No-op once any user exists."""
    if not AUTH_ENABLED or bcrypt is None:
        return
    if not INITIAL_ADMIN_USER or len(INITIAL_ADMIN_PASSWORD) < 8:
        return
    users = load_users()
    if users:
        return
    users[INITIAL_ADMIN_USER] = {
        "hash": bcrypt.hashpw(INITIAL_ADMIN_PASSWORD.encode(), bcrypt.gensalt()).decode(),
        "role": "admin",
    }
    save_users(users)


seed_initial_admin()


def family_view(username: str) -> dict:
    """A read-only slice of a user's data for cross-account viewing — only the
    Family Details + settings, never their chores/notes."""
    data = read_json(user_data_file(username)) or {}
    return {"username": username, "family": data.get("family"), "settings": data.get("settings")}


def data_file_for(session_token: str | None) -> Path:
    """The data file to read/write for this request: the shared file in open mode,
    or the authenticated user's file in multi-user mode."""
    if not AUTH_ENABLED:
        return SHARED_FILE
    return user_data_file(require_user(session_token))


# ── App + session routes ──────────────────────────────────────────────────────

@app.get("/")
def index():
    return FileResponse(HTML_FILE, headers=NO_CACHE)


@app.get("/api/me")
def me(session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    """Tell the frontend whether a login is required and who is signed in."""
    if not AUTH_ENABLED:
        return JSONResponse({"auth": False, "username": None}, headers=NO_CACHE)
    tok = session_token or bearer_token(authorization)
    if not tok or tok not in user_sessions:
        raise HTTPException(status_code=401, detail="Not authenticated")
    username = user_sessions[tok]
    return JSONResponse({"auth": True, "username": username, "role": user_role(username)}, headers=NO_CACHE)


@app.post("/api/login")
async def login(request: Request):
    if not AUTH_ENABLED:
        raise HTTPException(status_code=503, detail="Auth is disabled")
    if bcrypt is None:
        raise HTTPException(status_code=500, detail="bcrypt not installed")
    try:
        body = await request.json()
        username = body.get("username", "").strip().lower()
        password = body.get("password", "")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid request")

    hashed = user_hash(username)
    if not hashed or not bcrypt.checkpw(password.encode(), hashed.encode()):
        raise HTTPException(status_code=401, detail="Invalid username or password")

    token = secrets.token_hex(32)
    user_sessions[token] = username
    # Set the cookie on the RETURNED response — cookies set on an injected
    # Response param are dropped when you return a separate response object.
    # Return the token in the body too, so clients that can't rely on cookies
    # (iOS standalone web apps) can store it and send it as a Bearer header.
    resp = JSONResponse({"ok": True, "username": username, "token": token})
    resp.set_cookie(
        key="session_token", value=token,
        httponly=True, samesite="lax", secure=COOKIE_SECURE,
        max_age=60 * 60 * 24 * 30,  # 30 days
    )
    return resp


@app.post("/api/logout")
def logout(session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    user_sessions.pop(session_token or bearer_token(authorization), None)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("session_token")
    return resp


@app.post("/api/reset-request")
async def reset_request(request: Request):
    """A user asks the admin to reset their password. Records it and emails the
    admin. Always responds ok (never reveals whether the account exists)."""
    if not AUTH_ENABLED:
        raise HTTPException(status_code=404, detail="not found")
    try:
        username = (await request.json()).get("username", "").strip().lower()
    except Exception:
        username = ""
    if username and user_record(username):
        now = time.time()
        if now - _reset_last.get(username, 0) > 600:   # at most one email / 10 min
            _reset_last[username] = now
            reqs = [r for r in (read_json(RESET_FILE) or []) if r.get("username") != username]
            reqs.append({"username": username, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            try:
                atomic_write(RESET_FILE, json.dumps(reqs[-50:], indent=2))
            except OSError:
                pass
            send_reset_email(username)
    return JSONResponse({"ok": True})


@app.post("/api/change-password")
async def change_password(request: Request, session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    """A logged-in user changes their own password (current + new)."""
    tok = session_token or bearer_token(authorization)
    username = require_user(tok)
    if bcrypt is None:
        raise HTTPException(status_code=500, detail="bcrypt not installed")
    try:
        body = await request.json()
        current = body.get("current", "")
        new = body.get("new", "")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid request")
    rec = user_record(username)
    if not rec or not bcrypt.checkpw(current.encode(), rec["hash"].encode()):
        raise HTTPException(status_code=403, detail="Current password is incorrect")
    if len(new) < 8:
        raise HTTPException(status_code=400, detail="New password must be at least 8 characters")
    users = load_users()
    users[username] = {"hash": bcrypt.hashpw(new.encode(), bcrypt.gensalt()).decode(), "role": rec["role"]}
    save_users(users)
    # Sign out this user's OTHER sessions (keep the current one), and clear any
    # pending reset request for them.
    for t in [t for t, u in user_sessions.items() if u == username and t != tok]:
        user_sessions.pop(t, None)
    reqs = read_json(RESET_FILE) or []
    remaining = [r for r in reqs if r.get("username") != username]
    if len(remaining) != len(reqs):
        try:
            atomic_write(RESET_FILE, json.dumps(remaining, indent=2))
        except OSError:
            pass
    return JSONResponse({"ok": True})


@app.get("/api/data")
def get_data(session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    """Return the saved data object, or null if none exists yet."""
    return JSONResponse(read_json(data_file_for(session_token or bearer_token(authorization))), headers=NO_CACHE)


@app.post("/api/data")
async def post_data(request: Request, session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    """Persist the posted JSON data object to disk (atomic replace)."""
    target = data_file_for(session_token or bearer_token(authorization))   # enforces auth in multi-user mode
    body = await request.body()
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    try:
        atomic_write(target, json.dumps(data, indent=2))
    except OSError as e:
        return JSONResponse({"error": f"save failed: {e}"}, status_code=500)
    return JSONResponse({"ok": True})


# ── Cross-account viewing (multi-user mode) ───────────────────────────────────

@app.get("/api/members")
def list_members(session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    """Parents only: the accounts a parent may view (everyone)."""
    require_parent(session_token or bearer_token(authorization))
    users = load_users()
    return JSONResponse({"members": [{"username": u, "role": user_role(u, users)} for u in users]}, headers=NO_CACHE)


@app.get("/api/member-data/{username}")
def member_data(username: str, session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    """Parents only: a read-only Family Details view of any member."""
    require_parent(session_token or bearer_token(authorization))
    if user_record(username) is None:
        raise HTTPException(status_code=404, detail="No such user")
    return JSONResponse(family_view(username), headers=NO_CACHE)


@app.get("/api/main-family")
def main_family(session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    """Any signed-in member: the Family Details of a parent who has opted to share
    with children (settings.childrenCanViewFamily). Returns the first sharer, or 404."""
    require_user(session_token or bearer_token(authorization))
    users = load_users()
    for u in users:
        if user_role(u, users) in ("parent", "admin"):
            data = read_json(user_data_file(u)) or {}
            if (data.get("settings") or {}).get("childrenCanViewFamily"):
                return JSONResponse(family_view(u), headers=NO_CACHE)
    raise HTTPException(status_code=404, detail="No shared family")


# ── Admin routes (multi-user mode only) ───────────────────────────────────────

@app.get("/admin")
def serve_admin():
    if not AUTH_ENABLED:
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(ADMIN_FILE, headers=NO_CACHE)


@app.get("/api/admin/users")
def list_users(session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    require_admin(session_token or bearer_token(authorization))
    users = load_users()
    return JSONResponse({"users": [{"username": u, "role": user_role(u, users)} for u in users]}, headers=NO_CACHE)


@app.post("/api/admin/users")
async def add_user(request: Request, session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    require_admin(session_token or bearer_token(authorization))
    if bcrypt is None:
        raise HTTPException(status_code=500, detail="bcrypt not installed")
    try:
        body = await request.json()
        username = body.get("username", "").strip().lower()
        password = body.get("password", "")
        role = body.get("role", "member")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid request")

    if not username or not password:
        raise HTTPException(status_code=400, detail="Username and password required")
    if len(username) > 32 or not username.isalnum():
        raise HTTPException(status_code=400, detail="Username must be alphanumeric, max 32 chars")
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    if role not in ("member", "parent", "admin"):
        raise HTTPException(status_code=400, detail="Invalid role")

    users = load_users()
    if username in users:
        raise HTTPException(status_code=409, detail="User already exists")

    users[username] = {"hash": bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode(), "role": role}
    save_users(users)
    return JSONResponse({"ok": True, "username": username, "role": role})


@app.post("/api/admin/users/{username}/role")
async def set_user_role(username: str, request: Request, session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    admin_user = require_admin(session_token or bearer_token(authorization))
    try:
        body = await request.json()
        role = body.get("role", "")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid request")
    if role not in ("member", "parent", "admin"):
        raise HTTPException(status_code=400, detail="Invalid role")
    users = load_users()
    rec = user_record(username, users)
    if rec is None:
        raise HTTPException(status_code=404, detail="User not found")
    # Don't let the last admin demote themselves and lock everyone out.
    if username == admin_user and role != "admin":
        if not any(u != username and user_role(u, users) == "admin" for u in users):
            raise HTTPException(status_code=400, detail="You are the only admin — promote someone else first")
    users[username] = {"hash": rec["hash"], "role": role}
    save_users(users)
    return JSONResponse({"ok": True, "username": username, "role": role})


@app.post("/api/admin/users/{username}/password")
async def set_user_password(username: str, request: Request, session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    require_admin(session_token or bearer_token(authorization))
    if bcrypt is None:
        raise HTTPException(status_code=500, detail="bcrypt not installed")
    try:
        password = (await request.json()).get("password", "")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid request")
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    users = load_users()
    rec = user_record(username, users)
    if rec is None:
        raise HTTPException(status_code=404, detail="User not found")
    users[username] = {"hash": bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode(), "role": rec["role"]}
    save_users(users)
    # Force re-login everywhere for this user, and clear their pending reset request.
    for t in [t for t, u in user_sessions.items() if u == username]:
        user_sessions.pop(t, None)
    reqs = read_json(RESET_FILE) or []
    remaining = [r for r in reqs if r.get("username") != username]
    if len(remaining) != len(reqs):
        try:
            atomic_write(RESET_FILE, json.dumps(remaining, indent=2))
        except OSError:
            pass
    return JSONResponse({"ok": True, "username": username})


@app.get("/api/admin/reset-requests")
def list_reset_requests(session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    require_admin(session_token or bearer_token(authorization))
    return JSONResponse({"requests": read_json(RESET_FILE) or []}, headers=NO_CACHE)


@app.delete("/api/admin/users/{username}")
def delete_user(username: str, session_token: str | None = Cookie(default=None), authorization: str | None = Header(default=None)):
    admin_user = require_admin(session_token or bearer_token(authorization))
    if username == admin_user:
        raise HTTPException(status_code=400, detail="You can't delete your own account")
    users = load_users()
    if username not in users:
        raise HTTPException(status_code=404, detail="User not found")
    del users[username]
    save_users(users)
    # Their data_{username}.json is intentionally left on disk.
    return JSONResponse({"ok": True})


# ── Static assets ─────────────────────────────────────────────────────────────
# Declared last so it never shadows the routes above. Serves a whitelisted set of
# asset types sitting next to this script (the Dr. Note logos, the iOS icon).

ASSET_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
    ".css", ".js", ".woff", ".woff2", ".ttf",
}


@app.get("/{filename}")
def asset(filename: str):
    target = (APP_DIR / filename).resolve()
    if (
        target.parent != APP_DIR
        or target.suffix.lower() not in ASSET_SUFFIXES
        or not target.is_file()
    ):
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(target)
