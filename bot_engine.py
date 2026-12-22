"""
Mercury Rules & Automation Engine
Handles keyword matching, DM dispatching, and reply formatting.
"""

import os
import tempfile
import json
import re
from pathlib import Path
import meta_api
import database
from meta_api import send_private_reply, reply_to_comment, send_direct_message
from database import is_comment_processed, mark_comment_processed, get_video_automation

if os.getenv("VERCEL"):
    TRIGGERS_FILE = Path(tempfile.gettempdir()) / "triggers.json"
    bundled_triggers = Path(__file__).parent / "triggers.json"
    if not TRIGGERS_FILE.exists() and bundled_triggers.exists():
        import shutil
        try:
            shutil.copy2(bundled_triggers, TRIGGERS_FILE)
        except Exception:
            pass
else:
    TRIGGERS_FILE = Path(__file__).parent / "triggers.json"

# Anti-spam limits (configurable via environment)
try:
    USER_COOLDOWN_HOURS = float(os.getenv("USER_COOLDOWN_HOURS", "12"))
except Exception:
    USER_COOLDOWN_HOURS = 12.0
try:
    MAX_MESSAGES_PER_HOUR = int(os.getenv("MAX_MESSAGES_PER_HOUR", "50"))
except Exception:
    MAX_MESSAGES_PER_HOUR = 50

FOLLOW_CONFIRM_TOKENS = {"FOLLOWED", "DONE", "UNLOCKED"}


def load_triggers() -> dict:
    """Loads global triggers from DB settings (persistent) with file fallback."""
    try:
        stored = database.get_setting("GLOBAL_TRIGGERS_JSON")
        if stored:
            data = json.loads(stored)
            if isinstance(data, dict):
                data.setdefault("rules", [])
                return data
    except Exception as e:
        print(f"[TRIGGERS NOTICE] Could not read DB triggers: {e}")

    try:
        if TRIGGERS_FILE.exists():
            with open(TRIGGERS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("rules", [])
                return data
    except Exception as e:
        print(f"[TRIGGERS ERROR] Could not read triggers file: {e}")
    return {"rules": []}


def _keyword_matches(text_upper: str, kw_upper: str, match_type: str = "contains") -> bool:
    """Boundary-aware keyword matcher.

    - exact: full comment must equal the keyword.
    - contains: whole-word / whole-phrase match so short keywords like "AI"
      do not false-trigger inside "SAID", "WAITING" etc.
    """
    if not kw_upper:
        return False
    if match_type == "exact":
        return text_upper == kw_upper
    # Escape regex and allow flexible whitespace between phrase words
    parts = [re.escape(p) for p in kw_upper.split()]
    pattern = r"(?<![A-Z0-9_])" + r"\s+".join(parts) + r"(?![A-Z0-9_])"
    return re.search(pattern, text_upper) is not None


def find_matching_rule(text: str, triggers: dict):
    """Returns the first matching global rule, or None.

    NOTE: default_rule is intentionally NOT used as an automatic reply target
    because it causes every unrelated comment to receive a DM (spam / ban risk).
    """
    clean_text = (text or "").upper().strip()
    if not clean_text:
        return None

    for rule in triggers.get("rules", []) or []:
        if not isinstance(rule, dict):
            continue
        match_type = rule.get("match_type", "contains")
        for kw in rule.get("keywords", []) or []:
            kw_upper = str(kw).upper().strip()
            if not kw_upper:
                continue
            if kw_upper == "*":
                return rule
            if _keyword_matches(clean_text, kw_upper, match_type):
                return rule

    return None


def match_comment(comment_text: str, media_id: str = None):
    """
    Find matching rule:
    1. Checks video-specific automation first (if media_id provided).
    2. Fallbacks to global triggers in triggers.json / DB.
    """
    if media_id:
        video_rule = get_video_automation(media_id)
        if video_rule and video_rule.get("is_active"):
            keywords = video_rule.get("keywords", [])
            if isinstance(keywords, str):
                keywords = [k.strip() for k in keywords.split(",") if k.strip()]
            match_type = video_rule.get("match_type", "contains")
            clean_text = (comment_text or "").upper().strip()

            base_res = {
                "source": f"video:{media_id}",
                "caption": video_rule.get("caption", ""),
                "reply_dm": video_rule.get("reply_dm", ""),
                "reply_dm_2": video_rule.get("reply_dm_2", ""),
                "enable_follow_gate": bool(video_rule.get("enable_follow_gate")),
                "follow_gate_message": video_rule.get("follow_gate_message", ""),
                "unlocked_dm": video_rule.get("unlocked_dm", ""),
                "public_reply": video_rule.get("public_reply", "")
            }

            # Match wildcard or empty keywords = matches all comments on this video
            if not keywords or "*" in [str(k).strip() for k in keywords] or match_type == "any" or match_type == "contains_wildcard":
                base_res["matched_keyword"] = "ANY_COMMENT"
                return base_res

            for kw in keywords:
                kw_upper = str(kw).upper().strip()
                if not kw_upper:
                    continue
                if _keyword_matches(clean_text, kw_upper, match_type):
                    base_res["matched_keyword"] = kw
                    return base_res

    # Fallback to global triggers
    triggers = load_triggers()
    rule = find_matching_rule(comment_text, triggers)
    if rule:
        keywords = rule.get("keywords") or []
        return {
            "source": "global",
            "reply_dm": rule.get("reply_dm", ""),
            "reply_dm_2": rule.get("reply_dm_2", ""),
            "enable_follow_gate": False,
            "public_reply": rule.get("public_reply", ""),
            "matched_keyword": keywords[0] if keywords else "MATCH"
        }

    return None


def safe_format(template: str, username: str) -> str:
    """Safe token interpolator that never crashes on unmatched braces."""
    if not template:
        return ""
    u = username or "there"
    return template.replace("{username}", u).replace("{name}", u)


def _dm_ok(res) -> bool:
    """Returns True only when a Meta API send call actually succeeded."""
    if not isinstance(res, dict):
        return False
    if res.get("status") == "success":
        inner = res.get("response")
        if isinstance(inner, dict) and "error" in inner:
            return False
        return True
    if res.get("error") == 400:
        detail = res.get("detail", {})
        err = detail.get("error", {}) if isinstance(detail, dict) else {}
        # Subcode 2534023: comment already has a reply / already delivered previously
        if err.get("code") == -1 and err.get("error_subcode") == 2534023:
            print("[DM ALREADY SENT] Comment was already delivered previously.")
            return True
    if "error" in res:
        return False
    return bool(res.get("recipient_id") or res.get("message_id"))


def _is_self_account(username: str) -> bool:
    if not username:
        return False
    own = (meta_api.get_ig_username() or "").strip().lower().lstrip("@")
    if not own or own == "your_instagram_handle":
        return False
    return str(username).strip().lower().lstrip("@") == own


def process_incoming_comment(
    comment_id: str,
    media_id: str,
    username: str,
    comment_text: str,
    post_public_reply: bool = True,
    user_id: str = None
) -> dict:
    """
    Process an Instagram comment:
    1. Ignore empty / self-account comments.
    2. Check if already processed / ignored.
    3. Check if comment is a Follow-Gate confirmation ('FOLLOWED', 'DONE').
    4. Match video-specific rule or global keyword.
    5. Anti-spam cooldown & hourly rate limit.
    6. Atomically reserve comment to prevent duplicate sends.
    7. Handle Follow-Gate logic & 2-message sequence.
    8. Dispatch DM & Public Reply.
    9. Save result to database.
    """
    comment_text = comment_text or ""
    username = username or "user"
    clean_text = comment_text.upper().strip()

    if not comment_id:
        return {"status": "skipped", "reason": "missing_comment_id"}

    # --- 0. Never reply to our own account's comments (prevents self-spam loops)
    if _is_self_account(username):
        database.mark_comment_ignored(comment_id, media_id, "self_comment")
        return {"status": "skipped", "reason": "self_comment", "comment_id": comment_id}

    if not clean_text:
        return {"status": "skipped", "reason": "empty_comment", "comment_id": comment_id}

    if is_comment_processed(comment_id):
        return {"status": "skipped", "reason": "already_processed", "comment_id": comment_id}

    words = set(re.findall(r"\w+", clean_text))

    # --- 1. Follow-Gate Unlock Check ---
    if words.intersection(FOLLOW_CONFIRM_TOKENS):
        pending = database.get_pending_follow_gate(username)
        if pending and pending.get("status") == "pending":
            if not database.try_reserve_comment(comment_id, media_id, username, comment_text):
                return {"status": "skipped", "reason": "already_processed", "comment_id": comment_id}
            database.unlock_follow_gate(username)
            ig_handle = meta_api.get_ig_username()
            unlocked_template = pending.get("unlocked_dm") or f"Awesome! Thanks for following @{ig_handle}. Here is your unlocked link:\nhttps://www.instagram.com/{ig_handle}/"
            unlocked_text = safe_format(unlocked_template, username)

            print(f"\n[FOLLOW-GATE UNLOCKED] User: @{username} confirmed follow!")
            dm_res = send_private_reply(comment_id=comment_id, message_text=unlocked_text)

            pub_res = None
            if post_public_reply and _dm_ok(dm_res):
                pub_res = reply_to_comment(comment_id=comment_id, reply_text="Verified! Sent your unlocked link to DMs!")

            database.update_comment_result(comment_id, unlocked_text)
            return {
                "status": "follow_gate_unlocked",
                "username": username,
                "comment_id": comment_id,
                "dm_response": dm_res,
                "public_response": pub_res
            }

    # --- 2. Rule match ---
    rule = match_comment(comment_text, media_id=media_id)
    if not rule:
        # Remember ignored comments so they do not get re-evaluated every scan
        database.mark_comment_ignored(comment_id, media_id, "no_match")
        return {"status": "no_match", "comment_id": comment_id}

    # --- 3. Anti-spam checks (only for actual DM dispatch, not follow unlock) ---
    if database.was_user_contacted_recently(username, USER_COOLDOWN_HOURS):
        database.mark_comment_ignored(comment_id, media_id, "user_cooldown")
        return {"status": "cooldown_skipped", "reason": "user_cooldown", "comment_id": comment_id}

    if database.count_recent_messages(1.0) >= MAX_MESSAGES_PER_HOUR:
        print(f"[RATE LIMIT] Hourly cap ({MAX_MESSAGES_PER_HOUR}) reached. Deferring comment {comment_id}.")
        return {"status": "rate_limited", "reason": "hourly_cap", "comment_id": comment_id}

    # --- 4. Follow-Gate Check for this Reel ---
    is_gate_active = rule.get("enable_follow_gate", False)
    if is_gate_active:
        user_already_unlocked = database.is_user_unlocked(username, media_id)
        api_follows = meta_api.check_user_follows(user_id) if user_id else None

        if not user_already_unlocked and api_follows is not True:
            if not database.try_reserve_comment(comment_id, media_id, username, comment_text):
                return {"status": "skipped", "reason": "already_processed", "comment_id": comment_id}

            ig_handle = meta_api.get_ig_username()
            unlocked_content = rule.get("unlocked_dm") or rule.get("reply_dm") or f"Here is your link: https://www.instagram.com/{ig_handle}/"
            database.set_pending_follow_gate(
                username=username,
                media_id=media_id,
                comment_id=comment_id,
                unlocked_dm=unlocked_content,
                user_id=user_id or ""
            )

            gate_prompt = rule.get("follow_gate_message") or (
                f"Hey {{username}}! To unlock this link/guide, please follow @{ig_handle} first:\n\n"
                f"1. Follow: https://www.instagram.com/{ig_handle}/\n"
                "2. Once followed, reply 'FOLLOWED' to this DM to instantly get your link!"
            )
            reply_dm = safe_format(gate_prompt, username)
            public_reply = "Check your DMs to unlock the link!"

            print(f"\n[FOLLOW-GATE SENT] User: @{username} | Asking to follow @{ig_handle}")
            dm_res = meta_api.send_follow_gate_message(
                comment_id=comment_id,
                text=reply_dm,
                account_username=ig_handle,
                user_id=user_id
            )

            pub_res = None
            if post_public_reply and public_reply and _dm_ok(dm_res):
                pub_res = reply_to_comment(comment_id=comment_id, reply_text=public_reply)

            if _dm_ok(dm_res):
                database.update_comment_result(comment_id, reply_dm)
                return {
                    "status": "follow_gate_sent",
                    "username": username,
                    "comment_id": comment_id,
                    "dm_response": dm_res,
                    "public_response": pub_res
                }

            database.update_comment_result(comment_id, f"[FAILED] {json.dumps(dm_res, default=str)[:400]}")
            return {
                "status": "dm_failed",
                "username": username,
                "comment_id": comment_id,
                "dm_response": dm_res
            }

    # --- 5. Standard / 2-Message DM Sequence Dispatch ---
    reply_dm = safe_format(rule.get("reply_dm", ""), username)
    reply_dm_2 = safe_format(rule.get("reply_dm_2", ""), username)
    public_reply = safe_format(rule.get("public_reply", ""), username)

    if not reply_dm:
        database.mark_comment_ignored(comment_id, media_id, "empty_dm_template")
        return {"status": "no_match", "reason": "empty_dm_template", "comment_id": comment_id}

    # Atomically claim the comment BEFORE sending anything (no duplicate DMs)
    if not database.try_reserve_comment(comment_id, media_id, username, comment_text):
        return {"status": "skipped", "reason": "already_processed", "comment_id": comment_id}

    print(f"\n[MERCURY TRIGGER] User: @{username} | Media: {media_id} | Source: {rule.get('source')}")
    print(f"[COMMENT] '{comment_text}' -> Matched: {rule.get('matched_keyword')}")

    if reply_dm_2:
        print("[DISPATCHING 2-MESSAGE DM SEQUENCE]")
        dm_res = meta_api.send_two_dms(
            comment_id=comment_id,
            message1=reply_dm,
            message2=reply_dm_2,
            user_id=user_id
        )
    else:
        print(f"[DISPATCHING SINGLE DM] Text: {reply_dm[:60]}...")
        dm_res = send_private_reply(comment_id=comment_id, message_text=reply_dm)

    print(f"[DM RESULT] {dm_res}")
    dm_succeeded = _dm_ok(dm_res)

    if not dm_succeeded:
        # Do not post "Check your DMs!" if the DM failed. Record marker for analytics.
        database.update_comment_result(comment_id, f"[FAILED] {json.dumps(dm_res, default=str)[:400]}")
        return {
            "status": "dm_failed",
            "comment_id": comment_id,
            "username": username,
            "dm_response": dm_res
        }

    pub_res = None
    if post_public_reply and public_reply:
        pub_res = reply_to_comment(comment_id=comment_id, reply_text=public_reply)
        print(f"[PUBLIC REPLY RESULT] {pub_res}")

    database.update_comment_result(
        comment_id,
        f"{reply_dm} | {reply_dm_2}" if reply_dm_2 else reply_dm
    )

    return {
        "status": "success",
        "comment_id": comment_id,
        "username": username,
        "source": rule.get("source"),
        "matched_keyword": rule.get("matched_keyword"),
        "has_two_messages": bool(reply_dm_2),
        "dm_response": dm_res,
        "public_response": pub_res
    }
