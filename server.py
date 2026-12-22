"""
Mercury Meta Automation Engine (FastAPI)
Real-time Webhook Server, Video Automation Configurator, Performance Tracker, & Dashboard API.
"""

import os
import sys
import json
import re
import time
import hmac
import threading
from datetime import datetime
from pathlib import Path
from fastapi import FastAPI, Request, Response, Query, HTTPException, Body
from fastapi.responses import PlainTextResponse, JSONResponse, FileResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

BASE_DIR = Path(__file__).parent
sys.path.append(str(BASE_DIR))

load_dotenv(dotenv_path=BASE_DIR / ".env")

import meta_api
import bot_engine
import database
import poll_engine
import auth

app = FastAPI(title="Mercury Meta Automation Engine", version="2.2.0")

# CORS: same-origin dashboard only by default. Add explicit origins via env if needed.
_allowed_origins = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
if _allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization"],
    )


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


def get_valid_verify_tokens() -> set:
    """Returns set of authorized webhook verify tokens (env / DB only, no hardcoded values)."""
    tokens = {
        os.getenv("WEBHOOK_VERIFY_TOKEN", "").strip(),
        database.get_setting("WEBHOOK_VERIFY_TOKEN", "").strip()
    }
    tokens.discard("")
    return tokens

DASHBOARD_FILE = BASE_DIR / "static" / "dashboard.html"

# -------------------------------------------------------------
# AUTONOMOUS BACKGROUND COMMENT REPLIER ENGINE
# -------------------------------------------------------------

def _env_bool(name: str, default: bool = True) -> bool:
    val = os.getenv(name)
    if val is None or str(val).strip() == "":
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def is_replier_active() -> bool:
    """Persistent replier state.

    Order: DB setting REPLIER_ACTIVE -> env REPLIER_ENABLED (default false).
    Fail-safe by default: the bot stays paused until explicitly enabled via
    the dashboard toggle or REPLIER_ENABLED=true in the environment. This
    preserves the intentional temporary shutdown while persisting operator
    toggles across restarts.
    """
    try:
        val = database.get_setting("REPLIER_ACTIVE")
        if val is not None and str(val).strip() != "":
            return str(val).strip().lower() in ("1", "true", "yes", "on")
    except Exception:
        pass
    return _env_bool("REPLIER_ENABLED", False)


def set_replier_active(active: bool) -> bool:
    active = bool(active)
    try:
        database.save_setting("REPLIER_ACTIVE", "true" if active else "false")
    except Exception as e:
        print(f"[REPLIER STATE] Could not persist state: {e}")
    return active


REPLIER_ACTIVE = is_replier_active()
LAST_SCAN_AT = None
TOTAL_SCANS = 0
COMMENTS_REPLIED_SESSION = 0
POLL_INTERVAL_SECONDS = 45

_STATS_LOCK = threading.Lock()
_POLL_LOCK = threading.Lock()
_LAST_POLL_TIME = 0.0
MIN_POLL_INTERVAL_SECONDS = 15.0

# Login brute-force protection (per client IP)
_LOGIN_FAILURES = {}
_LOGIN_WINDOW_SECONDS = 300
_LOGIN_MAX_ATTEMPTS = 8
_LOGIN_LOCK = threading.Lock()


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_login_rate_limit(ip: str) -> bool:
    now = time.time()
    with _LOGIN_LOCK:
        attempts = [t for t in _LOGIN_FAILURES.get(ip, []) if now - t < _LOGIN_WINDOW_SECONDS]
        _LOGIN_FAILURES[ip] = attempts
        return len(attempts) < _LOGIN_MAX_ATTEMPTS


def _record_login_failure(ip: str):
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.setdefault(ip, []).append(time.time())


def _clear_login_failures(ip: str):
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.pop(ip, None)


def autonomous_polling_worker():
    global LAST_SCAN_AT, TOTAL_SCANS, COMMENTS_REPLIED_SESSION
    print("[MERCURY AUTONOMOUS REPLIER] Polling daemon initiated.")
    time.sleep(3)  # Brief warmup
    while True:
        try:
            is_active = is_replier_active()
            if is_active:
                new_found = poll_engine.scan_recent_comments(limit_media=12, dry_run=False)
                with _STATS_LOCK:
                    TOTAL_SCANS += 1
                    LAST_SCAN_AT = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
                    if new_found > 0:
                        COMMENTS_REPLIED_SESSION += new_found
                        print(f"[AUTONOMOUS REPLIER] {new_found} new comment(s) processed.")
        except Exception as e:
            print(f"[AUTONOMOUS REPLIER ERROR] {e}")
        time.sleep(POLL_INTERVAL_SECONDS)


# Start autonomous daemon thread (local environment)
if not os.getenv("VERCEL"):
    _polling_thread = threading.Thread(target=autonomous_polling_worker, daemon=True)
    _polling_thread.start()


# -------------------------------------------------------------
# DASHBOARD UI & AUTHENTICATION ROUTES
# -------------------------------------------------------------

@app.get("/favicon.ico")
async def favicon():
    return Response(content=b"", media_type="image/x-icon", status_code=204)


@app.post("/api/auth/login")
async def login(request: Request, payload: dict = Body(...)):
    client_ip = _client_ip(request)
    if not _check_login_rate_limit(client_ip):
        raise HTTPException(status_code=429, detail="Too many login attempts. Try again in a few minutes.")

    username = str(payload.get("username", "") or "")
    password = str(payload.get("password", "") or "")
    if not auth.verify_credentials(username, password):
        _record_login_failure(client_ip)
        raise HTTPException(status_code=401, detail="Access denied: Invalid operator credentials")

    _clear_login_failures(client_ip)
    token = auth.create_session_token(username)
    resp = JSONResponse(content={"status": "authenticated", "user": username})
    is_https = os.getenv("VERCEL") or request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    resp.set_cookie(
        key=auth.COOKIE_NAME,
        value=token,
        max_age=auth.SESSION_DURATION_SECONDS,
        httponly=True,
        samesite="lax",
        secure=bool(is_https),
        path="/"
    )
    return resp


@app.post("/api/auth/logout")
def logout():
    resp = JSONResponse(content={"status": "logged_out"})
    resp.delete_cookie(key=auth.COOKIE_NAME, path="/")
    return resp


@app.get("/api/auth/me")
def get_current_operator(request: Request):
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthenticated")
    return {"authenticated": True, "username": os.getenv("DASHBOARD_USERNAME", "theabeerkumar")}


@app.get("/", response_class=HTMLResponse)
@app.get("/dashboard", response_class=HTMLResponse)
async def serve_dashboard(request: Request):
    if auth.is_authenticated(request):
        for p in [BASE_DIR / "static" / "dashboard.html", BASE_DIR / "dashboard.html"]:
            if p.exists():
                with open(p, "r", encoding="utf-8") as f:
                    return HTMLResponse(content=f.read(), status_code=200)
        return HTMLResponse(content="<h1>Mercury Dashboard Loading...</h1>", status_code=200)

    # Operator not authenticated: serve login page
    for p in [BASE_DIR / "static" / "login.html", BASE_DIR / "login.html"]:
        if p.exists():
            with open(p, "r", encoding="utf-8") as f:
                return HTMLResponse(content=f.read(), status_code=200)
    return HTMLResponse(content="<h1>Mercury Authentication Portal Loading...</h1>", status_code=401)


@app.get("/privacy", response_class=HTMLResponse)
@app.get("/terms", response_class=HTMLResponse)
def serve_privacy_policy():
    contact_email = os.getenv("CONTACT_EMAIL", "support@mercury.local")
    return HTMLResponse(content=f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>Mercury Automation - Privacy Policy & Data Deletion</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; max-width: 800px; margin: 40px auto; padding: 0 20px; line-height: 1.6; color: #222; }}
    h1, h2 {{ color: #111; }}
    code {{ background: #f4f4f4; padding: 2px 6px; border-radius: 4px; }}
  </style>
</head>
<body>
  <h1>Privacy Policy — Mercury Automation</h1>
  <p><strong>Effective Date:</strong> November 2026</p>
  <p>Mercury Automation operates direct messaging and comment automation tools for Instagram creators and developers in full compliance with the Meta Platform Terms.</p>
  
  <h2>Information We Process</h2>
  <p>We only process public comment data, public Instagram usernames, and comment text submitted to our configured Instagram posts and reels to provide requested resources and direct messages.</p>
  
  <h2>Data Storage & Security</h2>
  <p>We do not sell, rent, or distribute personal data to third parties. Data is processed solely for conversational automation and analytics.</p>
  
  <h2>User Data Deletion Instructions</h2>
  <p>Users have the right to request deletion of their data at any time. To request deletion of your interaction history, please email <code>{contact_email}</code> with your Instagram username, or send a direct message with the keyword <code>DELETE DATA</code>. Your data will be permanently purged within 48 hours.</p>

  <h2>Contact</h2>
  <p>If you have any questions regarding privacy or data handling, contact: <code>{contact_email}</code>.</p>
</body>
</html>""", status_code=200)


# -------------------------------------------------------------
# REST API: SYSTEM & ANALYTICS
# -------------------------------------------------------------

@app.get("/api/status")
def get_system_status(request: Request):
    """Public healthcheck (minimal). Full diagnostics require operator auth."""
    if not auth.is_authenticated(request):
        return {
            "status": "online",
            "brand": "Mercury",
            "version": "2.2.0"
        }
    page_id = meta_api.get_page_id()
    ig_id = meta_api.get_ig_account_id()
    token = meta_api.get_page_access_token()
    ig_user = meta_api.get_ig_username()
    discord_url = database.get_setting("DISCORD_INVITE_URL") or os.getenv("DISCORD_INVITE_URL", "https://discord.gg/your-community")
    return {
        "status": "online",
        "brand": "Mercury",
        "version": "2.2.0",
        "service": "Mercury Instagram & Meta Growth Automation Engine",
        "instagram_account": ig_user,
        "page_id": page_id,
        "ig_business_id": ig_id,
        "has_access_token": bool(token),
        "has_app_secret": bool(meta_api.get_app_secret()),
        "graph_api_version": meta_api.GRAPH_API_VERSION,
        "processed_comments_total": database.get_all_processed_count(),
        "discord_community": discord_url,
        "webhook_url": "/webhook",
        "replier_active": is_replier_active()
    }


@app.get("/api/analytics")
def get_analytics(request: Request):
    """Returns deep performance metrics for DMs and Comment Replies."""
    auth.require_auth(request)
    summary = database.get_analytics_summary()
    with _STATS_LOCK:
        last_scan = LAST_SCAN_AT
        total_scans = TOTAL_SCANS
        session_processed = COMMENTS_REPLIED_SESSION
    active = is_replier_active()
    summary["brand"] = "Mercury"
    summary["engine_status"] = "Active & Polling" if active else "Paused"
    summary["replier_active"] = active
    summary["last_scan_at"] = last_scan or "Starting..."
    summary["total_scans"] = total_scans
    summary["session_processed"] = session_processed
    return summary


@app.get("/api/replier/status")
def get_replier_status(request: Request):
    auth.require_auth(request)
    with _STATS_LOCK:
        last_scan = LAST_SCAN_AT
        total_scans = TOTAL_SCANS
        session_processed = COMMENTS_REPLIED_SESSION
    return {
        "active": is_replier_active(),
        "last_scan_at": last_scan or "Starting...",
        "total_scans": total_scans,
        "session_processed": session_processed,
        "interval_seconds": POLL_INTERVAL_SECONDS,
        "total_processed_db": database.get_all_processed_count()
    }


@app.post("/api/replier/toggle")
def toggle_replier_status(request: Request):
    auth.require_auth(request)
    global REPLIER_ACTIVE
    REPLIER_ACTIVE = set_replier_active(not is_replier_active())
    return {
        "active": REPLIER_ACTIVE,
        "message": "Autonomous comment replier " + ("activated" if REPLIER_ACTIVE else "paused")
    }


# -------------------------------------------------------------
# REST API: VIDEO-SPECIFIC AUTOMATIONS
# -------------------------------------------------------------

@app.get("/api/videos")
def get_videos_with_automation(request: Request):
    """
    Fetches user's Instagram reels/videos from Meta Graph API
    and merges them with configured automations from SQLite DB.
    """
    auth.require_auth(request)
    try:
        remote_media = meta_api.get_recent_media(limit=30)
    except Exception as e:
        remote_media = []

    # Get local automations from DB
    automations = database.get_video_automations()

    # List of all media merged
    items = []
    seen_ids = set()

    # 1. First add any upcoming video presets that aren't yet on Instagram
    for mid, auto in automations.items():
        if auto.get("is_upcoming") == 1:
            items.append({
                "id": mid,
                "caption": auto.get("caption") or "Upcoming Video Preset",
                "permalink": auto.get("permalink") or "#",
                "thumbnail_url": auto.get("thumbnail_url") or "",
                "comments_count": 0,
                "media_type": "UPCOMING",
                "is_upcoming": True,
                "automation": auto
            })
            seen_ids.add(mid)

    # 2. Add real Instagram reels/posts
    for m in remote_media:
        mid = str(m.get("id"))
        auto = automations.get(mid)
        thumb = m.get("thumbnail_url") or m.get("media_url") or ""
        items.append({
            "id": mid,
            "caption": m.get("caption") or "",
            "permalink": m.get("permalink") or "",
            "thumbnail_url": thumb,
            "media_url": m.get("media_url") or "",
            "comments_count": m.get("comments_count", 0),
            "media_type": m.get("media_type", "VIDEO"),
            "timestamp": m.get("timestamp"),
            "is_upcoming": False,
            "automation": auto
        })
        seen_ids.add(mid)

    # 3. Add any other configured automations from DB not already in top 30
    for mid, auto in automations.items():
        if mid not in seen_ids and auto.get("is_active"):
            items.append({
                "id": mid,
                "caption": auto.get("caption") or "",
                "permalink": auto.get("permalink") or "",
                "thumbnail_url": auto.get("thumbnail_url") or "",
                "media_url": "",
                "comments_count": 0,
                "media_type": "VIDEO",
                "timestamp": auto.get("created_at"),
                "is_upcoming": False,
                "automation": auto
            })
            seen_ids.add(mid)

    return {
        "count": len(items),
        "active_automations_count": sum(1 for i in items if i.get("automation") and i["automation"].get("is_active")),
        "videos": items
    }


@app.post("/api/videos/automation")
async def set_video_automation(request: Request, payload: dict = Body(...)):
    auth.require_auth(request)
    """
    Sets or updates custom automation rules for a specific video or upcoming video.
    """
    media_id = payload.get("media_id")
    if not media_id:
        raise HTTPException(status_code=400, detail="media_id is required")

    keywords = payload.get("keywords", [])
    if isinstance(keywords, str):
        keywords = [k.strip() for k in keywords.split(",") if k.strip()]

    reply_dm = payload.get("reply_dm", "")
    reply_dm_2 = payload.get("reply_dm_2", "")
    public_reply = payload.get("public_reply", "")
    permalink = payload.get("permalink", "")
    caption = payload.get("caption", "")
    thumbnail_url = payload.get("thumbnail_url", "")
    match_type = payload.get("match_type", "contains")
    is_active = 1 if payload.get("is_active", True) else 0
    is_upcoming = 1 if payload.get("is_upcoming", False) else 0
    enable_follow_gate = 1 if payload.get("enable_follow_gate") else 0
    follow_gate_message = payload.get("follow_gate_message", "")
    unlocked_dm = payload.get("unlocked_dm", "")

    saved = database.save_video_automation(
        media_id=media_id,
        keywords=keywords,
        reply_dm=reply_dm,
        public_reply=public_reply,
        permalink=permalink,
        caption=caption,
        thumbnail_url=thumbnail_url,
        match_type=match_type,
        is_active=is_active,
        is_upcoming=is_upcoming,
        reply_dm_2=reply_dm_2,
        enable_follow_gate=enable_follow_gate,
        follow_gate_message=follow_gate_message,
        unlocked_dm=unlocked_dm
    )

    return {"status": "success", "automation": saved}


@app.delete("/api/videos/automation/{media_id}")
def delete_video_automation_by_path(media_id: str, request: Request):
    auth.require_auth(request)
    success = database.delete_video_automation(media_id)
    return {"status": "deleted" if success else "not_found", "media_id": media_id}


@app.delete("/api/videos/automation")
def delete_video_automation_by_query(request: Request, media_id: str = Query(...)):
    auth.require_auth(request)
    success = database.delete_video_automation(media_id)
    return {"status": "deleted" if success else "not_found", "media_id": media_id}


# -------------------------------------------------------------
# REST API: COMMENTS & DM LOGS
# -------------------------------------------------------------

@app.get("/api/comments")
def get_comments(request: Request, limit: int = 50, search: str = None):
    auth.require_auth(request)
    comments = database.get_recent_processed_comments(limit=limit, search=search)
    return {
        "count": len(comments),
        "comments": comments
    }


@app.delete("/api/comments/{comment_id}")
def delete_comment(comment_id: str, request: Request):
    auth.require_auth(request)
    success = database.delete_processed_comment(comment_id)
    return {"status": "deleted" if success else "not_found", "comment_id": comment_id}


# -------------------------------------------------------------
# REST API: GLOBAL TRIGGERS
# -------------------------------------------------------------

@app.get("/api/triggers")
def get_triggers(request: Request):
    auth.require_auth(request)
    return bot_engine.load_triggers()


@app.post("/api/triggers")
async def save_triggers(request: Request, payload: dict = Body(...)):
    auth.require_auth(request)
    if not isinstance(payload, dict) or not isinstance(payload.get("rules", []), list):
        raise HTTPException(status_code=400, detail="Invalid triggers payload")

    # Persist in DB settings (survives local restarts) + best-effort file mirror
    try:
        database.save_setting("GLOBAL_TRIGGERS_JSON", json.dumps(payload, ensure_ascii=False))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not save triggers: {e}")

    try:
        triggers_file = bot_engine.TRIGGERS_FILE
        with open(triggers_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[TRIGGERS NOTICE] Could not mirror triggers to file: {e}")

    return {"status": "saved", "triggers": payload}


# -------------------------------------------------------------
# REST API: CREDENTIALS & CUSTOM SETTINGS
# -------------------------------------------------------------

def mask_token(val: str, prefix_len: int = 4, suffix_len: int = 4) -> str:
    """Masks secret tokens so real tokens are never exposed in browser HTML/DevTools."""
    if not val:
        return ""
    val_str = str(val).strip()
    if len(val_str) <= (prefix_len + suffix_len):
        return "••••••••"
    return f"{val_str[:prefix_len]}{'•' * 18}{val_str[-suffix_len:]}"


def _sync_settings_to_env(new_settings: dict):
    """Synchronizes updated settings into local .env if present."""
    env_file = BASE_DIR / ".env"
    if not env_file.exists():
        return
    try:
        with open(env_file, "r", encoding="utf-8") as f:
            lines = f.readlines()
        
        updated_lines = []
        found_keys = set()
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in line:
                k, _ = line.split("=", 1)
                k_clean = k.strip()
                if k_clean in new_settings:
                    updated_lines.append(f"{k_clean}={new_settings[k_clean]}\n")
                    found_keys.add(k_clean)
                    continue
            updated_lines.append(line)
        
        for k, v in new_settings.items():
            if k not in found_keys:
                updated_lines.append(f"{k}={v}\n")
                
        with open(env_file, "w", encoding="utf-8") as f:
            f.writelines(updated_lines)
    except Exception as e:
        print(f"[ENV SYNC NOTICE] Could not sync settings to .env: {e}")


@app.get("/api/settings")
def get_settings(request: Request):
    """Returns configured credentials and settings with sensitive tokens securely masked."""
    auth.require_auth(request)
    raw_token = meta_api.get_page_access_token()
    raw_page_id = meta_api.get_page_id()
    raw_ig_id = meta_api.get_ig_account_id()
    raw_app_id = database.get_setting("APP_ID") or os.getenv("APP_ID", "")
    raw_webhook_token = database.get_setting("WEBHOOK_VERIFY_TOKEN") or os.getenv("WEBHOOK_VERIFY_TOKEN", "")
    raw_ig_username = meta_api.get_ig_username()
    raw_discord = database.get_setting("DISCORD_INVITE_URL") or os.getenv("DISCORD_INVITE_URL", "")
    raw_dash_user = database.get_setting("DASHBOARD_USERNAME") or os.getenv("DASHBOARD_USERNAME", "admin")
    has_dash_pass = bool(database.get_setting("DASHBOARD_PASSWORD") or os.getenv("DASHBOARD_PASSWORD"))

    return {
        "page_access_token_masked": mask_token(raw_token, 4, 4),
        "page_access_token_set": bool(raw_token),
        "page_id": raw_page_id,
        "ig_business_account_id": raw_ig_id,
        "app_id": raw_app_id,
        "webhook_verify_token": raw_webhook_token,
        "has_app_secret": bool(meta_api.get_app_secret()),
        "ig_username": raw_ig_username,
        "discord_invite_url": raw_discord,
        "dashboard_username": raw_dash_user,
        "dashboard_password_set": has_dash_pass
    }


@app.post("/api/settings")
async def update_settings(request: Request, payload: dict = Body(...)):
    """Saves custom tokens and credentials into SQLite database and syncs to .env."""
    auth.require_auth(request)
    allowed_keys = {
        "PAGE_ACCESS_TOKEN", "PAGE_ID", "IG_BUSINESS_ACCOUNT_ID",
        "APP_ID", "WEBHOOK_VERIFY_TOKEN", "META_APP_SECRET", "IG_USERNAME",
        "DISCORD_INVITE_URL", "DASHBOARD_USERNAME", "DASHBOARD_PASSWORD"
    }
    to_save = {}
    for k, v in payload.items():
        k_upper = k.upper().strip()
        if k_upper in allowed_keys and v is not None:
            # Strip newlines/control chars to prevent .env line injection
            v_str = str(v).replace("\r", "").replace("\n", "").strip()
            # If user kept the masked placeholder string (e.g. contains '••••'), do not overwrite
            if "•" in v_str:
                continue
            to_save[k_upper] = v_str

    if to_save:
        database.save_settings(to_save)
        _sync_settings_to_env(to_save)

    return {
        "status": "success",
        "message": "Custom credentials updated successfully",
        "updated_keys": list(to_save.keys())
    }


@app.post("/api/settings/test-connection")
async def test_meta_connection(request: Request, payload: dict = Body(None)):
    """Tests the configured or provided Meta credentials against the official Graph API."""
    auth.require_auth(request)
    token = (payload or {}).get("page_access_token") if payload else None
    if not token or "•" in token:
        token = meta_api.get_page_access_token()

    ig_id = (payload or {}).get("ig_business_account_id") if payload else None
    if not ig_id:
        ig_id = meta_api.get_ig_account_id()

    page_id = (payload or {}).get("page_id") if payload else None
    if not page_id:
        page_id = meta_api.get_page_id()

    if not token:
        return {
            "success": False,
            "stage": "token_check",
            "message": "No Page Access Token provided or configured. Please enter your Meta token."
        }

    import ssl
    import urllib.request
    import urllib.error
    headers = {"User-Agent": "Mercury/1.0", "Authorization": f"Bearer {token}"}
    ctx = ssl.create_default_context()

    # 1. Test token validity via /me (token sent via header, never in URL/logs)
    target_endpoint = f"{meta_api.BASE_URL}/me?fields=id,name"
    try:
        req = urllib.request.Request(target_endpoint, headers=headers)
        with urllib.request.urlopen(req, timeout=8, context=ctx) as resp:
            page_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_msg = str(e)
        try:
            err_body = json.loads(e.read().decode("utf-8"))
            err_msg = err_body.get("error", {}).get("message", err_msg)
        except Exception:
            pass
        return {
            "success": False,
            "stage": "page_verification",
            "message": f"Token verification failed: {err_msg}"
        }
    except Exception as e:
        return {
            "success": False,
            "stage": "network",
            "message": f"Connection error: {str(e)}"
        }

    # 2. Test Instagram Business Account if ID provided
    ig_data = None
    if ig_id:
        try:
            ig_endpoint = f"{meta_api.BASE_URL}/{ig_id}?fields=id,username,name"
            req_ig = urllib.request.Request(ig_endpoint, headers=headers)
            with urllib.request.urlopen(req_ig, timeout=8, context=ctx) as resp_ig:
                ig_data = json.loads(resp_ig.read().decode("utf-8"))
        except Exception as e:
            ig_data = {"warning": f"Could not verify IG account: {str(e)}"}

    return {
        "success": True,
        "message": "Meta Graph API credentials verified successfully!",
        "page": page_data,
        "instagram": ig_data
    }


@app.get("/api/cron/poll")
def cron_poll(request: Request, limit: int = 2):
    """
    Vercel Cron endpoint: triggered automatically by Vercel scheduler or external ping
    to poll for incoming comments on serverless deployment.
    Protected with debouncing and optional CRON_SECRET verification.
    """
    global _LAST_POLL_TIME

    # Cron authentication: CRON_SECRET (env or DB) is mandatory unless the
    # caller is an authenticated dashboard operator.
    cron_secret = (database.get_setting("CRON_SECRET") or os.getenv("CRON_SECRET", "")).strip()
    if cron_secret:
        auth_header = request.headers.get("Authorization", "")
        param_secret = request.query_params.get("secret", "")
        bearer = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
        authorized = (bearer and hmac.compare_digest(bearer, cron_secret)) or (
            param_secret and hmac.compare_digest(param_secret, cron_secret)
        )
        if not authorized:
            raise HTTPException(status_code=401, detail="Unauthorized: Invalid cron secret")
    elif not auth.is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized: cron secret or operator session required")

    if not is_replier_active():
        return {
            "status": "paused",
            "message": "Mercury replier is paused.",
            "processed_comments": 0,
            "duration_seconds": 0.0,
            "total_in_db": database.get_all_processed_count(),
            "active_automations": sum(1 for a in database.get_video_automations().values() if a.get("is_active")),
            "scanned_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
        }

    limit = max(1, min(int(limit or 2), 10))
    now = time.time()

    # Debounce protection: minimum 15 seconds between runs to protect Meta rate limits
    if (now - _LAST_POLL_TIME) < MIN_POLL_INTERVAL_SECONDS:
        return {
            "status": "debounced",
            "message": "Scan recently completed. Meta API rate limit protected.",
            "duration_seconds": 0.0,
            "total_in_db": database.get_all_processed_count(),
            "active_automations": sum(1 for a in database.get_video_automations().values() if a.get("is_active")),
            "scanned_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
        }

    with _POLL_LOCK:
        _LAST_POLL_TIME = now
        t0 = time.time()
        processed = poll_engine.scan_recent_comments(limit_media=limit, dry_run=False, max_batch=3)
        elapsed = round(time.time() - t0, 2)
        return {
            "status": "success",
            "processed_comments": processed,
            "duration_seconds": elapsed,
            "total_in_db": database.get_all_processed_count(),
            "active_automations": sum(1 for a in database.get_video_automations().values() if a.get("is_active")),
            "scanned_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
        }


# -------------------------------------------------------------
# REST API: INTERACTIVE TESTER & MANUAL ACTIONS
# -------------------------------------------------------------

@app.post("/api/test-trigger")
async def test_trigger(request: Request, payload: dict = Body(...)):
    auth.require_auth(request)
    comment_text = payload.get("comment_text", "")
    media_id = payload.get("media_id", "")
    username = payload.get("username", "creative_builder")

    clean_text = comment_text.upper().strip()
    words = set(re.findall(r"\w+", clean_text))

    # Follow-Gate simulation check (read-only: does NOT write to the real database)
    if words.intersection({"FOLLOWED", "DONE", "UNLOCKED"}):
        pending = database.get_pending_follow_gate(username)
        ig_handle = meta_api.get_ig_username()
        unlocked_text = (pending.get("unlocked_dm") if pending else "") or f"Awesome! Thanks for following @{ig_handle}. Here is your unlocked link:\nhttps://www.instagram.com/{ig_handle}/"
        return {
            "matched": True,
            "source": "follow_gate_unlock",
            "matched_keyword": "FOLLOWED",
            "is_follow_gate": False,
            "is_unlocked": True,
            "rendered_dm": bot_engine.safe_format(unlocked_text, username),
            "rendered_dm_2": "",
            "rendered_public_reply": "Follow verified! Sent your unlocked link to DMs!"
        }

    match = bot_engine.match_comment(comment_text, media_id=media_id)
    if not match:
        return {
            "matched": False,
            "message": "No rule or keyword matched."
        }

    is_follow_gate = match.get("enable_follow_gate", False)
    if is_follow_gate:
        unlocked_template = match.get("unlocked_dm") or match.get("reply_dm", "")
        ig_handle = meta_api.get_ig_username()
        gate_msg = match.get("follow_gate_message") or (
            f"Hey {{username}}! To unlock this link/guide, please make sure you follow @{ig_handle} first:\n\n"
            f"1. Follow: https://www.instagram.com/{ig_handle}/\n"
            "2. Once followed, reply 'FOLLOWED' to this DM to instantly get your link!"
        )
        return {
            "matched": True,
            "source": match.get("source"),
            "matched_keyword": match.get("matched_keyword"),
            "is_follow_gate": True,
            "rendered_dm": bot_engine.safe_format(gate_msg, username),
            "rendered_dm_2": "",
            "unlocked_preview": bot_engine.safe_format(unlocked_template, username),
            "rendered_public_reply": "Check your DMs to unlock the link!"
        }

    reply_dm = bot_engine.safe_format(match.get("reply_dm", ""), username)
    reply_dm_2 = bot_engine.safe_format(match.get("reply_dm_2", ""), username)

    return {
        "matched": True,
        "source": match.get("source"),
        "matched_keyword": match.get("matched_keyword"),
        "is_follow_gate": False,
        "has_two_messages": bool(reply_dm_2),
        "rendered_dm": reply_dm,
        "rendered_dm_2": reply_dm_2,
        "rendered_public_reply": bot_engine.safe_format(match.get("public_reply", ""), username)
    }


@app.post("/api/scan")
def trigger_manual_scan(request: Request):
    auth.require_auth(request)
    """Runs an immediate scan across recent reels for new comments."""
    if not is_replier_active():
        return {
            "status": "paused",
            "message": "Replier is paused. Resume it before running a manual scan.",
            "new_comments_processed": 0,
            "total_processed_now": database.get_all_processed_count()
        }
    with _POLL_LOCK:
        new_found = poll_engine.scan_recent_comments(limit_media=5, dry_run=False, max_batch=5)
    return {
        "status": "completed",
        "new_comments_processed": new_found,
        "total_processed_now": database.get_all_processed_count()
    }


# -------------------------------------------------------------
# OFFICIAL META WEBHOOK HANDLERS
# -------------------------------------------------------------

@app.get("/webhook")
async def verify_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge")
):
    valid_tokens = get_valid_verify_tokens()
    token_ok = bool(hub_verify_token) and any(hmac.compare_digest(str(hub_verify_token), t) for t in valid_tokens)

    if hub_mode == "subscribe" and token_ok and hub_challenge is not None:
        print("[MERCURY WEBHOOK VERIFY] Verified successfully.")
        return PlainTextResponse(content=str(hub_challenge))

    print("[MERCURY WEBHOOK VERIFY] Verification failed. Token mismatch.")
    raise HTTPException(status_code=403, detail="Verification token mismatch")


@app.post("/webhook")
async def handle_webhook(request: Request):
    # 1. Read bounded body and verify Meta HMAC-SHA256 signature BEFORE trusting any payload
    raw_body = await request.body()
    if len(raw_body) > 1_000_000:
        raise HTTPException(status_code=413, detail="Webhook payload too large")
    signature = request.headers.get("X-Hub-Signature-256", "")
    if not meta_api.verify_webhook_signature(raw_body, signature):
        print("[WEBHOOK SECURITY] Rejected request with missing/invalid signature.")
        raise HTTPException(status_code=403, detail="Invalid webhook signature")

    if not is_replier_active():
        return {"status": "paused", "message": "Mercury replier is paused."}

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    print(f"\n[MERCURY EVENT RECEIVED] {json.dumps(payload, indent=2)}")

    entry_list = payload.get("entry", []) if isinstance(payload, dict) else []
    results = []
    ig_id = str(meta_api.get_ig_account_id() or "")
    page_id = str(meta_api.get_page_id() or "")
    own_handles = {
        (meta_api.get_ig_username() or "").strip().lower().lstrip("@"),
        (database.get_setting("IG_USERNAME") or "").strip().lower().lstrip("@"),
    }
    own_handles.discard("")
    own_handles.discard("your_instagram_handle")

    allowed_entry_ids = {x for x in (ig_id, page_id) if x}

    for entry in entry_list:
        if not isinstance(entry, dict):
            continue
        entry_id = str(entry.get("id") or "")
        if entry_id and allowed_entry_ids and entry_id not in allowed_entry_ids:
            print(f"[WEBHOOK SECURITY] Ignoring entry for unconfigured account id {entry_id}.")
            continue

        # 1. Instagram comments changes
        changes = entry.get("changes", []) or []
        for change in changes:
            if not isinstance(change, dict):
                continue
            field = change.get("field")
            val = change.get("value", {}) or {}
            if not isinstance(val, dict):
                continue

            if field in ("comments", "comment"):
                # Ignore deletions / hides
                verb = (val.get("verb") or "add").lower()
                if verb not in ("add", "added", ""):
                    continue

                cid = val.get("id") or val.get("comment_id")
                text = val.get("text") or val.get("message", "")
                media = val.get("media", {})
                media_id = media.get("id") if isinstance(media, dict) else (val.get("media_id") or val.get("post_id"))
                from_user = val.get("from", {}) or {}
                if not isinstance(from_user, dict):
                    from_user = {}
                username = from_user.get("username") or from_user.get("name", "user")
                user_id = from_user.get("id")
                user_id_str = str(user_id or "")

                # Never process our own account's comments / events
                if (ig_id and user_id_str == ig_id) or (page_id and user_id_str == page_id):
                    continue
                if str(username or "").strip().lower().lstrip("@") in own_handles:
                    continue

                if cid and text:
                    print(f"[Mercury Comment Event] @{username} on media {media_id}: '{text[:80]}'")
                    try:
                        res = bot_engine.process_incoming_comment(
                            comment_id=cid,
                            media_id=media_id,
                            username=username,
                            comment_text=text,
                            post_public_reply=True,
                            user_id=user_id
                        )
                        results.append(res)
                    except Exception as e:
                        print(f"[WEBHOOK COMMENT ERROR] {e}")

        # 2. Direct Messages (messaging events)
        messaging = entry.get("messaging", []) or []
        for msg_event in messaging:
            if not isinstance(msg_event, dict):
                continue
            sender_id = str((msg_event.get("sender", {}) or {}).get("id") or "")
            msg = msg_event.get("message", {}) or {}
            msg_text = msg.get("text", "") or ""

            if not sender_id or not msg_text or msg.get("is_echo"):
                continue
            if sender_id in (ig_id, page_id) and sender_id:
                continue

            print(f"[Mercury Direct Message] from {sender_id}: '{msg_text[:80]}'")
            clean_msg = msg_text.upper().strip()
            words = set(re.findall(r"\w+", clean_msg))
            dm_cid = f"dm_{sender_id}_{msg.get('mid') or msg_event.get('timestamp') or int(time.time())}"

            if database.is_comment_processed(dm_cid):
                continue

            # If user replied FOLLOWED / DONE in DM, unlock their pending resource
            if words.intersection(bot_engine.FOLLOW_CONFIRM_TOKENS):
                unlocked_gate = database.unlock_follow_gate(user_id=sender_id)
                if unlocked_gate:
                    database.mark_comment_processed(dm_cid, "dm", sender_id, msg_text, "follow_gate_unlocked")
                    ig_handle = meta_api.get_ig_username()
                    unlocked_text = unlocked_gate.get("unlocked_dm") or f"Awesome! Thanks for following @{ig_handle}. Here is your unlocked link:\nhttps://www.instagram.com/{ig_handle}/"
                    print(f"[Follow-Gate] Unlocked via DM for user {sender_id}. Sending link...")
                    meta_api.send_direct_message(recipient_id=sender_id, message_text=unlocked_text)
                    results.append({"status": "follow_gate_unlocked_via_dm", "user_id": sender_id})
                    continue

            # Anti-spam cooldown / hourly cap for DM keyword replies
            if database.was_user_contacted_recently(sender_id, bot_engine.USER_COOLDOWN_HOURS):
                database.mark_comment_ignored(dm_cid, "dm", "user_cooldown")
                continue
            if database.count_recent_messages(1.0) >= bot_engine.MAX_MESSAGES_PER_HOUR:
                continue

            # Keyword match for direct message (explicit rules only, no default spam rule)
            dm_rule = bot_engine.match_comment(msg_text)
            if dm_rule and dm_rule.get("reply_dm"):
                if not database.try_reserve_comment(dm_cid, "dm", sender_id, msg_text):
                    continue
                reply_text = bot_engine.safe_format(dm_rule.get("reply_dm", ""), "")
                res1 = meta_api.send_direct_message(recipient_id=sender_id, message_text=reply_text)
                if dm_rule.get("reply_dm_2") and bot_engine._dm_ok(res1):
                    time.sleep(1.2)
                    reply_text_2 = bot_engine.safe_format(dm_rule.get("reply_dm_2", ""), "")
                    meta_api.send_direct_message(recipient_id=sender_id, message_text=reply_text_2)
                database.update_comment_result(dm_cid, reply_text)
                results.append({"status": "dm_keyword_replied", "sender": sender_id, "matched": dm_rule.get("matched_keyword")})
                continue

            results.append({"status": "dm_received", "sender": sender_id})

    return {"status": "ok", "results": results}


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    print(f"Starting Mercury Meta Automation Server on port {port}...")
    print(f"Dashboard available at: http://localhost:{port}/")
    uvicorn.run(app, host="0.0.0.0", port=port)
