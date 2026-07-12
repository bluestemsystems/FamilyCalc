#!/usr/bin/env python3
"""
Family Calculator backend — self-hosted sync server (FastAPI).

Two modes, selected automatically by whether ADMIN_PASSWORD is set:

  OPEN MODE   (no ADMIN_PASSWORD)  — single shared data.json, no login.
                                     This is the zero-setup desktop build and the
                                     original single-family self-hosted behavior.
  MULTI-USER  (ADMIN_PASSWORD set) — session auth (bcrypt + httpOnly cookie),
                                     per-user data files, and a /admin panel to
                                     add/remove users.

Endpoints:
  GET  /              -> the app (index.html)
  GET  /admin         -> the admin panel (multi-user mode only)
  GET  /api/me        -> {auth:false} in open mode; {auth:true,username} or 401 in multi-user
  POST /api/login     -> authenticate a user, set session cookie   (multi-user)
  POST /api/logout    -> clear the session cookie                  (multi-user)
  GET  /api/data      -> this user's saved data (or the shared data in open mode), or null
  POST /api/data      -> persist this user's data (atomic write)
  POST /api/admin/login          -> authenticate admin             (multi-user)
  POST /api/admin/logout         -> clear admin session            (multi-user)
  GET  /api/admin/users          -> list users                     (multi-user)
  POST /api/admin/users          -> add a user                     (multi-user)
  DELETE /api/admin/users/{name} -> remove a user (keeps data file) (multi-user)
  GET  /<asset>       -> whitelisted static files next to this script (logos, icon)

Data lives in DATA_DIR (default /app/data; mount a volume there). In open mode the
single file is data.json; in multi-user mode each user has data_{username}.json and
the credential list is users.json.

Setup (multi-user):  pip install fastapi "uvicorn[standard]" bcrypt
                     ADMIN_PASSWORD=... uvicorn server:app --host 0.0.0.0 --port 8765
Run (open mode):     uvicorn server:app --host 0.0.0.0 --port 8765

Original app + UI/financial logic by Bluestem Systems. The session-auth / multi-user
backend is adapted, with thanks, from Nate's self-hosted fork (nn04).
"""

import json
import os
import secrets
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

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
AUTH_ENABLED   = bool(ADMIN_PASSWORD)
# Send the Secure cookie flag when the browser reaches us over HTTPS directly
# (e.g. Tailscale serve). Behind a proxy that terminates TLS, leave it unset.
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "false").lower() in ("1", "true", "yes")

app = FastAPI(title="Family Calculator")

NO_CACHE = {"Cache-Control": "no-store"}

# In-memory session stores. Sessions do not survive a restart — users simply log
# in again after a redeploy (fine for a household; persist here later if wanted).
user_sessions: dict[str, str] = {}   # token -> username
admin_sessions: dict[str, bool] = {}  # token -> True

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


def require_admin(admin_token: str | None):
    if not admin_token or admin_token not in admin_sessions:
        raise HTTPException(status_code=401, detail="Not authenticated")


def require_parent(session_token: str | None) -> str:
    """Resolve the caller and require the parent role (for cross-account viewing)."""
    username = require_user(session_token)
    if user_role(username) != "parent":
        raise HTTPException(status_code=403, detail="Parent access required")
    return username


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
        if user_role(u, users) == "parent":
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


@app.post("/api/admin/login")
async def admin_login(request: Request):
    if not AUTH_ENABLED:
        raise HTTPException(status_code=503, detail="Auth is disabled")
    try:
        body = await request.json()
        password = body.get("password", "")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid request")

    if not secrets.compare_digest(password, ADMIN_PASSWORD):
        raise HTTPException(status_code=401, detail="Invalid password")

    token = secrets.token_hex(32)
    admin_sessions[token] = True
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        key="admin_token", value=token,
        httponly=True, samesite="lax", secure=COOKIE_SECURE,
        max_age=60 * 60 * 4,  # 4 hours
    )
    return resp


@app.post("/api/admin/logout")
def admin_logout(admin_token: str | None = Cookie(default=None)):
    admin_sessions.pop(admin_token, None)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("admin_token")
    return resp


@app.get("/api/admin/users")
def list_users(admin_token: str | None = Cookie(default=None)):
    require_admin(admin_token)
    users = load_users()
    return JSONResponse({"users": [{"username": u, "role": user_role(u, users)} for u in users]})


@app.post("/api/admin/users")
async def add_user(request: Request, admin_token: str | None = Cookie(default=None)):
    require_admin(admin_token)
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
    if role not in ("member", "parent"):
        raise HTTPException(status_code=400, detail="Invalid role")

    users = load_users()
    if username in users:
        raise HTTPException(status_code=409, detail="User already exists")

    users[username] = {"hash": bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode(), "role": role}
    save_users(users)
    return JSONResponse({"ok": True, "username": username, "role": role})


@app.post("/api/admin/users/{username}/role")
async def set_user_role(username: str, request: Request, admin_token: str | None = Cookie(default=None)):
    require_admin(admin_token)
    try:
        body = await request.json()
        role = body.get("role", "")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid request")
    if role not in ("member", "parent"):
        raise HTTPException(status_code=400, detail="Invalid role")
    users = load_users()
    rec = user_record(username, users)
    if rec is None:
        raise HTTPException(status_code=404, detail="User not found")
    users[username] = {"hash": rec["hash"], "role": role}
    save_users(users)
    return JSONResponse({"ok": True, "username": username, "role": role})


@app.delete("/api/admin/users/{username}")
def delete_user(username: str, admin_token: str | None = Cookie(default=None)):
    require_admin(admin_token)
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
