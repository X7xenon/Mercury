"""
SQLite Database manager for Mercury
Keeps track of processed comments, conversations, and per-video automation rules.
"""

import os
import json
import tempfile
import sqlite3
from pathlib import Path
from datetime import datetime

if os.getenv("VERCEL"):
    tmp_db = Path(tempfile.gettempdir()) / "bot_data.db"
    bundled_db = Path(__file__).parent / "bot_data.db"
    if not tmp_db.exists() and bundled_db.exists():
        import shutil
        try:
            shutil.copy2(bundled_db, tmp_db)
        except Exception as e:
            print(f"[DB VERCEL SEED NOTICE] Could not copy bundled db to tmp: {e}")
    DB_PATH = tmp_db
else:
    DB_PATH = Path(__file__).parent / "bot_data.db"


_INITIALIZED = False


_DB_LOCK = __import__("threading").Lock()


def get_db():
    global _INITIALIZED
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 15000")
    except Exception:
        pass
    if not _INITIALIZED:
        with _DB_LOCK:
            if not _INITIALIZED:
                _INITIALIZED = True
                try:
                    cur = conn.execute("SELECT count(*) as count FROM video_automations")
                    count = cur.fetchone()["count"]
                    if count == 0:
                        init_db()
                except sqlite3.OperationalError:
                    init_db()
    return conn


def init_db():
    with sqlite3.connect(DB_PATH, timeout=15) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE IF NOT EXISTS processed_comments (
                comment_id TEXT PRIMARY KEY,
                media_id TEXT,
                username TEXT,
                comment_text TEXT,
                reply_sent TEXT,
                processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                sender_id TEXT PRIMARY KEY,
                username TEXT,
                last_message TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS video_automations (
                media_id TEXT PRIMARY KEY,
                permalink TEXT,
                caption TEXT,
                thumbnail_url TEXT,
                keywords TEXT,
                match_type TEXT DEFAULT 'contains',
                reply_dm TEXT,
                reply_dm_2 TEXT,
                public_reply TEXT,
                enable_follow_gate INTEGER DEFAULT 0,
                follow_gate_message TEXT,
                unlocked_dm TEXT,
                is_active INTEGER DEFAULT 1,
                is_upcoming INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_follow_gates (
                username TEXT PRIMARY KEY,
                user_id TEXT,
                media_id TEXT,
                comment_id TEXT,
                unlocked_dm TEXT,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                unlocked_at TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ignored_comments (
                comment_id TEXT PRIMARY KEY,
                media_id TEXT,
                reason TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # Safe migrations for existing databases
        columns = [c[1] for c in conn.execute("PRAGMA table_info(video_automations)").fetchall()]
        if "reply_dm_2" not in columns:
            conn.execute("ALTER TABLE video_automations ADD COLUMN reply_dm_2 TEXT")
        if "enable_follow_gate" not in columns:
            conn.execute("ALTER TABLE video_automations ADD COLUMN enable_follow_gate INTEGER DEFAULT 0")
        if "follow_gate_message" not in columns:
            conn.execute("ALTER TABLE video_automations ADD COLUMN follow_gate_message TEXT")
        if "unlocked_dm" not in columns:
            conn.execute("ALTER TABLE video_automations ADD COLUMN unlocked_dm TEXT")

        # 1. Load from seed_data.json if present
        seed_file = Path(__file__).parent / "seed_data.json"
        loaded_seed = False
        if seed_file.exists():
            try:
                with open(seed_file, "r", encoding="utf-8") as sf:
                    seed_payload = json.load(sf)
                
                # Seed video automations.
                # INSERT OR IGNORE: seed must NEVER overwrite rules edited in the
                # dashboard on restart / cold start. Missing reels are still added.
                for a in seed_payload.get("video_automations", []):
                    mid = str(a.get("media_id"))
                    kws = a.get("keywords", [])
                    kw_str = json.dumps(kws) if isinstance(kws, list) else str(kws)
                    conn.execute("""
                        INSERT OR IGNORE INTO video_automations
                        (media_id, permalink, caption, thumbnail_url, keywords, match_type, reply_dm, reply_dm_2, public_reply, enable_follow_gate, follow_gate_message, unlocked_dm, is_active, is_upcoming)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        mid,
                        a.get("permalink", ""),
                        a.get("caption", ""),
                        a.get("thumbnail_url", ""),
                        kw_str,
                        a.get("match_type", "contains"),
                        a.get("reply_dm", ""),
                        a.get("reply_dm_2", ""),
                        a.get("public_reply", ""),
                        a.get("enable_follow_gate", 0),
                        a.get("follow_gate_message", ""),
                        a.get("unlocked_dm", ""),
                        a.get("is_active", 1),
                        a.get("is_upcoming", 0)
                    ))

                # Seed processed comments
                for pc in seed_payload.get("processed_comments", []):
                    cid = str(pc.get("comment_id"))
                    conn.execute("""
                        INSERT OR IGNORE INTO processed_comments
                        (comment_id, media_id, username, comment_text, reply_sent, processed_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (
                        cid,
                        str(pc.get("media_id", "")),
                        pc.get("username", ""),
                        pc.get("comment_text", ""),
                        pc.get("reply_sent", ""),
                        pc.get("processed_at", datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))
                    ))
                conn.commit()
                loaded_seed = True
            except Exception as e:
                print(f"[DB SEED ERROR] {e}")

        # Also repair old rows: ensure ignored table exists for older databases
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ignored_comments (
                comment_id TEXT PRIMARY KEY,
                media_id TEXT,
                reason TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 2. Clean fallback for default sample preset automations
        if not loaded_seed:
            sample_defaults = [
                (
                    "sample_upcoming_reel_001",
                    "https://www.instagram.com/reel/sample_upcoming_reel/",
                    "Upcoming Project Launch Reel: Automate Instagram Comments & DMs with Mercury! Drop 'DEMO' in the comments to receive early access.",
                    "",
                    json.dumps(["DEMO", "ACCESS", "LINK", "START", "*"]),
                    "contains",
                    "Hey {username}! Thanks for showing interest in Mercury Automation!\n\nWe will share your early access details with you soon. Let us know what you think!",
                    "You can customize this second message in the Mercury Dashboard for your video automation.",
                    "Check your DMs! Just sent you the early access link.",
                    0,
                    "",
                    "",
                    1,
                    1
                )
            ]
            for v in sample_defaults:
                conn.execute("""
                    INSERT OR IGNORE INTO video_automations 
                    (media_id, permalink, caption, thumbnail_url, keywords, match_type, reply_dm, reply_dm_2, public_reply, enable_follow_gate, follow_gate_message, unlocked_dm, is_active, is_upcoming)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, v)

        conn.commit()


def is_comment_processed(comment_id: str) -> bool:
    if not comment_id:
        return True
    with get_db() as conn:
        cur = conn.execute("SELECT 1 FROM processed_comments WHERE comment_id = ?", (comment_id,))
        if cur.fetchone() is not None:
            return True
        cur = conn.execute("SELECT 1 FROM ignored_comments WHERE comment_id = ?", (comment_id,))
        return cur.fetchone() is not None


def try_reserve_comment(comment_id: str, media_id: str, username: str, comment_text: str) -> bool:
    """Atomically claims a comment before any DM is sent.

    Prevents duplicate DMs when webhook retries / parallel serverless
    containers / poller scan the same comment at the same time.
    """
    with get_db() as conn:
        cur = conn.execute("""
            INSERT OR IGNORE INTO processed_comments
            (comment_id, media_id, username, comment_text, reply_sent, processed_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (comment_id, media_id, username, comment_text, "", datetime.utcnow()))
        conn.commit()
        return cur.rowcount > 0


def update_comment_result(comment_id: str, reply_sent: str):
    with get_db() as conn:
        conn.execute(
            "UPDATE processed_comments SET reply_sent = ?, processed_at = ? WHERE comment_id = ?",
            (reply_sent, datetime.utcnow(), comment_id)
        )
        conn.commit()


def mark_comment_processed(comment_id: str, media_id: str, username: str, comment_text: str, reply_sent: str):
    with get_db() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO processed_comments 
            (comment_id, media_id, username, comment_text, reply_sent, processed_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (comment_id, media_id, username, comment_text, reply_sent, datetime.utcnow()))
        conn.commit()


def mark_comment_ignored(comment_id: str, media_id: str, reason: str):
    if not comment_id:
        return
    with get_db() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO ignored_comments (comment_id, media_id, reason, created_at)
            VALUES (?, ?, ?, ?)
        """, (comment_id, media_id, reason, datetime.utcnow()))
        conn.commit()


def was_user_contacted_recently(username: str, hours: float = 12.0) -> bool:
    """Anti-spam: has this user already received a DM in the cooldown window?"""
    if not username:
        return False
    try:
        hours = float(hours)
    except Exception:
        hours = 12.0
    cutoff = datetime.utcnow().timestamp() - (hours * 3600)
    cutoff_dt = datetime.utcfromtimestamp(cutoff).strftime("%Y-%m-%d %H:%M:%S")
    with get_db() as conn:
        row = conn.execute("""
            SELECT 1 FROM processed_comments
            WHERE LOWER(username) = LOWER(?)
              AND processed_at >= ?
              AND reply_sent IS NOT NULL
              AND reply_sent != ''
              AND reply_sent NOT LIKE '[FAILED%'
        """, (username.strip(), cutoff_dt)).fetchone()
        return row is not None


def count_recent_messages(hours: float = 1.0) -> int:
    """Anti-spam: number of messages dispatched in the last N hours."""
    try:
        hours = float(hours)
    except Exception:
        hours = 1.0
    cutoff_dt = datetime.utcfromtimestamp(datetime.utcnow().timestamp() - hours * 3600).strftime("%Y-%m-%d %H:%M:%S")
    with get_db() as conn:
        row = conn.execute("""
            SELECT count(*) as count FROM processed_comments
            WHERE processed_at >= ?
              AND reply_sent IS NOT NULL
              AND reply_sent != ''
              AND reply_sent NOT LIKE '[FAILED%'
        """, (cutoff_dt,)).fetchone()
        return row["count"] if row else 0


def delete_processed_comment(comment_id: str) -> bool:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM processed_comments WHERE comment_id = ?", (comment_id,))
        conn.commit()
        return cur.rowcount > 0


def get_recent_processed_comments(limit: int = 100, search: str = None) -> list:
    with get_db() as conn:
        if search:
            query = """
                SELECT * FROM processed_comments 
                WHERE username LIKE ? OR comment_text LIKE ? OR reply_sent LIKE ? OR media_id LIKE ?
                ORDER BY processed_at DESC LIMIT ?
            """
            s = f"%{search}%"
            rows = conn.execute(query, (s, s, s, s, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM processed_comments ORDER BY processed_at DESC LIMIT ?", (limit,)).fetchall()
        
        return [dict(r) for r in rows]


def get_all_processed_count() -> int:
    with get_db() as conn:
        cur = conn.execute("SELECT count(*) as count FROM processed_comments")
        row = cur.fetchone()
        return row["count"] if row else 0


def get_analytics_summary() -> dict:
    with get_db() as conn:
        total = conn.execute("SELECT count(*) as count FROM processed_comments").fetchone()["count"]
        unique_users = conn.execute("SELECT count(DISTINCT username) as count FROM processed_comments").fetchone()["count"]
        active_video_automations = conn.execute("SELECT count(*) as count FROM video_automations WHERE is_active = 1").fetchone()["count"]
        
        # Today's count
        today_str = datetime.utcnow().strftime("%Y-%m-%d")
        today_count = conn.execute(
            "SELECT count(*) as count FROM processed_comments WHERE DATE(processed_at) = ?", 
            (today_str,)
        ).fetchone()["count"]

        # Most recent 14 days breakdown (latest days first, then reversed for chart)
        history_rows = conn.execute("""
            SELECT DATE(processed_at) as day, count(*) as count 
            FROM processed_comments 
            GROUP BY DATE(processed_at) 
            ORDER BY day DESC LIMIT 14
        """).fetchall()
        history_rows = list(reversed(history_rows))

        # Real success/failure stats based on stored delivery markers
        failed_count = conn.execute(
            "SELECT count(*) as count FROM processed_comments WHERE reply_sent LIKE '[FAILED%'"
        ).fetchone()["count"]
        delivered_count = conn.execute(
            "SELECT count(*) as count FROM processed_comments WHERE reply_sent IS NOT NULL AND reply_sent != '' AND reply_sent NOT LIKE '[FAILED%'"
        ).fetchone()["count"]
        attempted_count = delivered_count + failed_count
        success_rate = round((delivered_count / attempted_count) * 100, 1) if attempted_count > 0 else 100.0

        # Top reels/videos by engagement
        top_media_rows = conn.execute("""
            SELECT media_id, count(*) as count 
            FROM processed_comments 
            WHERE media_id IS NOT NULL AND media_id != ''
            GROUP BY media_id 
            ORDER BY count DESC LIMIT 6
        """).fetchall()

        # Extract keyword distribution
        all_comments = conn.execute("SELECT comment_text FROM processed_comments").fetchall()
        kw_counts = {}
        for r in all_comments:
            text = (r["comment_text"] or "").upper().strip()
            # check common words
            for token in text.split():
                clean_tok = "".join(c for c in token if c.isalnum())
                if len(clean_tok) >= 2:
                    kw_counts[clean_tok] = kw_counts.get(clean_tok, 0) + 1
        
        sorted_kws = sorted(kw_counts.items(), key=lambda x: x[1], reverse=True)[:8]

        # Estimated time saved: 2 mins per DM exchange
        minutes_saved = total * 2
        hours_saved = round(minutes_saved / 60, 1)

        return {
            "total_dms": total,
            "total_comments_replied": total,
            "unique_users": unique_users,
            "today_count": today_count,
            "active_video_automations": active_video_automations,
            "hours_saved": hours_saved,
            "delivery_success_rate": success_rate,
            "delivered_count": delivered_count,
            "failed_count": failed_count,
            "history": [dict(r) for r in history_rows],
            "top_media": [dict(r) for r in top_media_rows],
            "top_keywords": [{"keyword": k, "count": v} for k, v in sorted_kws]
        }


# --- Video-specific automation rules ---

def get_video_automations() -> dict:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM video_automations ORDER BY updated_at DESC").fetchall()
        result = {}
        for r in rows:
            data = dict(r)
            try:
                data["keywords"] = json.loads(data["keywords"]) if data["keywords"] else []
            except Exception:
                data["keywords"] = [k.strip() for k in data["keywords"].split(",") if k.strip()]
            result[data["media_id"]] = data
        return result


def get_video_automation(media_id: str, only_active: bool = False) -> dict:
    if not media_id:
        return None
    with get_db() as conn:
        query = "SELECT * FROM video_automations WHERE media_id = ?"
        if only_active:
            query += " AND is_active = 1"
        row = conn.execute(query, (media_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        try:
            data["keywords"] = json.loads(data["keywords"]) if data["keywords"] else []
        except Exception:
            data["keywords"] = [k.strip() for k in data["keywords"].split(",") if k.strip()]
        return data


def save_video_automation(
    media_id: str,
    keywords: list,
    reply_dm: str,
    public_reply: str,
    permalink: str = "",
    caption: str = "",
    thumbnail_url: str = "",
    match_type: str = "contains",
    is_active: int = 1,
    is_upcoming: int = 0,
    reply_dm_2: str = "",
    enable_follow_gate: int = 0,
    follow_gate_message: str = "",
    unlocked_dm: str = ""
) -> dict:
    kw_json = json.dumps(keywords if isinstance(keywords, list) else [keywords])
    now = datetime.utcnow()
    with get_db() as conn:
        conn.execute("""
            INSERT INTO video_automations 
            (media_id, permalink, caption, thumbnail_url, keywords, match_type, reply_dm, reply_dm_2, public_reply, enable_follow_gate, follow_gate_message, unlocked_dm, is_active, is_upcoming, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(media_id) DO UPDATE SET
                permalink = excluded.permalink,
                caption = excluded.caption,
                thumbnail_url = COALESCE(NULLIF(excluded.thumbnail_url, ''), video_automations.thumbnail_url),
                keywords = excluded.keywords,
                match_type = excluded.match_type,
                reply_dm = excluded.reply_dm,
                reply_dm_2 = excluded.reply_dm_2,
                public_reply = excluded.public_reply,
                enable_follow_gate = excluded.enable_follow_gate,
                follow_gate_message = excluded.follow_gate_message,
                unlocked_dm = excluded.unlocked_dm,
                is_active = excluded.is_active,
                is_upcoming = excluded.is_upcoming,
                updated_at = excluded.updated_at
        """, (
            media_id, permalink, caption, thumbnail_url, kw_json, match_type,
            reply_dm, reply_dm_2, public_reply, enable_follow_gate, follow_gate_message, unlocked_dm,
            is_active, is_upcoming, now, now
        ))
        conn.commit()
    return get_video_automation(media_id)


def delete_video_automation(media_id: str) -> bool:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM video_automations WHERE media_id = ?", (media_id,))
        conn.commit()
        return cur.rowcount > 0


# --- Follow Gate Management ---

def get_pending_follow_gate(username: str = None, user_id: str = None) -> dict:
    with get_db() as conn:
        if username:
            row = conn.execute("""
                SELECT * FROM pending_follow_gates 
                WHERE LOWER(username) = LOWER(?) AND status = 'pending'
                ORDER BY created_at DESC LIMIT 1
            """, (username.strip(),)).fetchone()
            if row:
                return dict(row)
        if user_id:
            row = conn.execute("""
                SELECT * FROM pending_follow_gates 
                WHERE user_id = ? AND status = 'pending'
                ORDER BY created_at DESC LIMIT 1
            """, (str(user_id).strip(),)).fetchone()
            if row:
                return dict(row)
        return None


def set_pending_follow_gate(username: str, media_id: str, comment_id: str, unlocked_dm: str, user_id: str = ""):
    if not username and not user_id:
        return
    clean_username = username.strip().lower() if username else f"user_{user_id}"
    with get_db() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO pending_follow_gates 
            (username, user_id, media_id, comment_id, unlocked_dm, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?)
        """, (clean_username, str(user_id or ""), media_id, comment_id, unlocked_dm, datetime.utcnow()))
        conn.commit()


def unlock_follow_gate(username: str = None, user_id: str = None) -> dict:
    gate = get_pending_follow_gate(username=username, user_id=user_id)
    if gate:
        now = datetime.utcnow()
        with get_db() as conn:
            conn.execute("""
                UPDATE pending_follow_gates 
                SET status = 'unlocked', unlocked_at = ?
                WHERE username = ?
            """, (now, gate["username"]))
            conn.commit()
            gate["status"] = "unlocked"
            gate["unlocked_at"] = now
            return gate
    return None


def is_user_unlocked(username: str, media_id: str = None) -> bool:
    if not username:
        return False
    with get_db() as conn:
        if media_id:
            row = conn.execute("""
                SELECT 1 FROM pending_follow_gates 
                WHERE LOWER(username) = LOWER(?) AND media_id = ? AND status = 'unlocked'
            """, (username.strip(), media_id)).fetchone()
        else:
            row = conn.execute("""
                SELECT 1 FROM pending_follow_gates 
                WHERE LOWER(username) = LOWER(?) AND status = 'unlocked'
            """, (username.strip(),)).fetchone()
        return row is not None


# -------------------------------------------------------------
# DYNAMIC CREDENTIALS & SETTINGS STORAGE
# -------------------------------------------------------------

def get_setting(key: str, default: str = None) -> str:
    """Retrieve a configuration setting from the database, fallback to default."""
    if not key:
        return default
    with get_db() as conn:
        cur = conn.execute("SELECT value FROM settings WHERE key = ?", (key.strip().upper(),))
        row = cur.fetchone()
        if row and row["value"] is not None and str(row["value"]).strip() != "":
            return str(row["value"]).strip()
        return default


def get_all_settings() -> dict:
    """Retrieve all configuration settings stored in the database."""
    with get_db() as conn:
        cur = conn.execute("SELECT key, value FROM settings")
        return {row["key"]: row["value"] for row in cur.fetchall()}


def save_setting(key: str, value: str):
    """Save or update a single configuration setting."""
    if not key:
        return
    clean_key = key.strip().upper()
    clean_val = str(value).strip() if value is not None else ""
    with get_db() as conn:
        conn.execute("""
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
        """, (clean_key, clean_val))
        conn.commit()


def save_settings(settings_dict: dict):
    """Save or update multiple configuration settings in one transaction."""
    if not settings_dict:
        return
    with get_db() as conn:
        for k, v in settings_dict.items():
            if k and v is not None:
                clean_key = str(k).strip().upper()
                clean_val = str(v).strip()
                conn.execute("""
                    INSERT INTO settings (key, value, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
                """, (clean_key, clean_val))
        conn.commit()


init_db()
