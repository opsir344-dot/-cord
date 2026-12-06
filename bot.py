#!/usr/bin/env python3
"""
Amazon Account Manager — Telegram bot (@AMAZON_STORAGE_bot)

Admin-only. Each admin has a private database (no shared accounts).
Primary admin can /addadmin @username and /deladmin.

Flow (counts as 1 account only when BOTH match):
  1) Pipe line:  email|pass|cookie|uuid
  2) Success card with the SAME email
"""

from __future__ import annotations

import asyncio

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from telegram import Update, InputFile
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
ADMINS_PATH = DATA_DIR / "admins.json"
ENV_PATH = ROOT / ".env"

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("amz-mgr")

_user_locks: dict[int, asyncio.Lock] = {}


def _lock_for(uid: int) -> asyncio.Lock:
    if uid not in _user_locks:
        _user_locks[uid] = asyncio.Lock()
    return _user_locks[uid]


def load_env() -> None:
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
PRIMARY_ADMINS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "1354799881").replace(" ", "").split(",")
    if x.strip().isdigit()
}


# ── admins (persisted) ──────────────────────────────────────────────────
def _load_admins_file() -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not ADMINS_PATH.exists():
        return {"admins": {}, "usernames": {}, "pending_usernames": {}}
    try:
        data = json.loads(ADMINS_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"admins": {}, "usernames": {}, "pending_usernames": {}}
        data.setdefault("admins", {})
        data.setdefault("usernames", {})
        data.setdefault("pending_usernames", {})
        return data
    except Exception:
        return {"admins": {}, "usernames": {}, "pending_usernames": {}}


def _save_admins_file(data: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = ADMINS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(ADMINS_PATH)


def all_admin_ids() -> set[int]:
    data = _load_admins_file()
    ids = set(PRIMARY_ADMINS)
    for k in data.get("admins") or {}:
        try:
            ids.add(int(k))
        except Exception:
            pass
    return ids


def is_admin(uid: int | None) -> bool:
    return bool(uid and int(uid) in all_admin_ids())


def is_primary(uid: int | None) -> bool:
    return bool(uid and int(uid) in PRIMARY_ADMINS)


def register_admin(uid: int, username: str | None = None) -> None:
    data = _load_admins_file()
    data["admins"][str(uid)] = {
        "id": int(uid),
        "username": (username or "").lstrip("@").lower() or None,
        "added_at": datetime.now(timezone.utc).isoformat(),
    }
    if username:
        data["usernames"][username.lstrip("@").lower()] = int(uid)
    _save_admins_file(data)


def remove_admin(uid: int) -> bool:
    if uid in PRIMARY_ADMINS:
        return False
    data = _load_admins_file()
    removed = data["admins"].pop(str(uid), None) is not None
    data["usernames"] = {
        u: i for u, i in (data.get("usernames") or {}).items() if int(i) != int(uid)
    }
    _save_admins_file(data)
    return removed


def add_pending_username(username: str, added_by: int) -> None:
    uname = username.lstrip("@").lower()
    data = _load_admins_file()
    data.setdefault("pending_usernames", {})[uname] = {
        "username": uname,
        "added_by": int(added_by),
        "added_at": datetime.now(timezone.utc).isoformat(),
    }
    _save_admins_file(data)


def claim_pending_by_user(uid: int, username: str | None) -> bool:
    """If this username was pre-approved, register admin now. Returns True if claimed."""
    if not username:
        return False
    uname = username.lstrip("@").lower()
    data = _load_admins_file()
    pending = data.get("pending_usernames") or {}
    if uname not in pending:
        return False
    pending.pop(uname, None)
    data["pending_usernames"] = pending
    _save_admins_file(data)
    register_admin(uid, uname)
    user_dir(uid)
    return True


# ── per-admin storage (isolated) ────────────────────────────────────────
def user_dir(uid: int) -> Path:
    d = DATA_DIR / "users" / str(int(uid))
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path(uid: int) -> Path:
    return user_dir(uid) / "accounts.json"


def pending_path(uid: int) -> Path:
    return user_dir(uid) / "pending.json"


def _empty_db() -> dict:
    return {"accounts": {}, "updated_at": None}


def load_db(uid: int) -> dict:
    path = db_path(uid)
    if not path.exists():
        return _empty_db()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "accounts" not in data:
            return _empty_db()
        return data
    except Exception:
        log.exception("DB load failed uid=%s", uid)
        return _empty_db()


def save_db(uid: int, data: dict) -> None:
    path = db_path(uid)
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def clear_db(uid: int) -> int:
    db = load_db(uid)
    n = len(db.get("accounts") or {})
    save_db(uid, _empty_db())
    save_pending(uid, {})
    return n


def load_pending(uid: int) -> dict:
    path = pending_path(uid)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_pending(uid: int, data: dict) -> None:
    path = pending_path(uid)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def save_complete(uid: int, account: dict) -> str:
    email = account["email"].lower()
    db = load_db(uid)
    account["email"] = email
    account["completed_at"] = datetime.now(timezone.utc).isoformat()
    account["owner_id"] = int(uid)
    db["accounts"][email] = account
    save_db(uid, db)
    return email


def migrate_legacy_shared_db() -> None:
    """One-time: move old shared accounts.json into first primary admin's folder."""
    old = DATA_DIR / "accounts.json"
    old_pend = DATA_DIR / "pending.json"
    if not old.exists():
        return
    primary = sorted(PRIMARY_ADMINS)[0] if PRIMARY_ADMINS else None
    if not primary:
        return
    target = db_path(primary)
    if target.exists():
        return
    try:
        data = json.loads(old.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("accounts"):
            save_db(primary, data)
            log.info("Migrated legacy accounts.json → user %s (%s accounts)",
                     primary, len(data.get("accounts") or {}))
        old.rename(old.with_suffix(".json.legacy"))
    except Exception:
        log.exception("legacy migrate failed")
    if old_pend.exists():
        try:
            pend = json.loads(old_pend.read_text(encoding="utf-8"))
            if isinstance(pend, dict):
                # pending was keyed by admin id already
                for k, v in pend.items():
                    try:
                        save_pending(int(k), {str(k): v} if not isinstance(v, dict) or "type" not in v else {"half": v})
                    except Exception:
                        pass
            old_pend.rename(old_pend.with_suffix(".json.legacy"))
        except Exception:
            pass


# ── parsers ─────────────────────────────────────────────────────────────
def parse_pipe(text: str) -> dict | None:
    text = text.strip()
    parts = text.split("|")
    if len(parts) < 4 or "@" not in parts[0]:
        return None
    email = parts[0].strip()
    pwd = parts[1].strip()
    uuid = parts[-1].strip()
    cookie = "|".join(parts[2:-1]).strip()
    if not re.fullmatch(r"[0-9a-fA-F\-]{36}", uuid):
        return None
    if "@" not in email:
        return None
    return {
        "type": "pipe",
        "email": email.lower(),
        "pipe_password": pwd,
        "cookie": cookie,
        "uuid": uuid,
        "raw_pipe": text[:5000],
    }



def parse_mail_combo(text: str) -> dict | None:
    """New format: email|pass|refresh_token|client_id[|extra_email]
    (Graph / MailViewer style — saved as complete account in one shot.)
    """
    text = (text or "").strip()
    if "|" not in text or "@" not in text:
        return None
    # single line only for this helper
    line = text.splitlines()[0].strip()
    parts = [p.strip() for p in line.split("|")]
    if len(parts) < 4:
        return None
    email, password, refresh, client_id = parts[0], parts[1], parts[2], parts[3]
    extra_email = parts[4].strip().lower() if len(parts) >= 5 and "@" in parts[4] else ""
    if "@" not in email:
        return None
    # refresh tokens are long; cookie uuid pipes are different (uuid at end)
    if len(refresh) < 40:
        return None
    # client_id often UUID
    return {
        "type": "mail_combo",
        "email": email.lower(),
        "password": password,
        "refresh_token": refresh,
        "client_id": client_id,
        "extra_email": extra_email,
        "raw_pipe": line[:5000],
        "name": None,
        "cookie": "",
        "uuid": client_id if re.fullmatch(r"[0-9a-fA-F\-]{36}", client_id) else "",
        "pipe_password": password,
    }


def extract_all_mail_combos(text: str) -> list[dict]:
    found, seen = [], set()
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        c = parse_mail_combo(line)
        if not c:
            continue
        em = c["email"]
        if em in seen:
            continue
        seen.add(em)
        found.append(c)
    return found


def _find(patterns: list[str], text: str) -> str | None:
    for p in patterns:
        m = re.search(p, text, re.I | re.M)
        if m:
            return m.group(1).strip()
    return None


def parse_success_card(text: str) -> dict | None:
    low = text.lower()
    if "email:" not in low:
        return None
    if "amazon" not in low and "password:" not in low and "proxy" not in low:
        if not re.search(r"password\s*:", low):
            return None

    email = _find(
        [r"📧\s*Email:\s*(\S+@\S+)", r"Email:\s*(\S+@\S+)"],
        text,
    )
    if not email:
        return None
    email = email.strip().rstrip(".,;")
    name = _find([r"👤\s*Name:\s*(.+)", r"Name:\s*(.+)"], text)
    password = _find([r"🔒\s*Password:\s*(\S+)", r"Password:\s*(\S+)"], text)
    proxy_country = _find(
        [r"🌍\s*Proxy Country:\s*(.+)", r"Proxy Country:\s*(.+)"], text
    )
    proxy_ip = _find(
        [r"🌐\s*Proxy Exit IP:\s*(\S+)", r"Proxy Exit IP:\s*(\S+)"], text
    )
    proxy_used = _find(
        [r"🕸\s*Proxy Used:\s*(\S+)", r"Proxy Used:\s*(\S+)"], text
    )
    proxy_score = _find(
        [r"📊\s*Proxy Score:\s*(\S+)", r"Proxy Score:\s*(\S+)"], text
    )
    return {
        "type": "success",
        "email": email.lower(),
        "name": (name or "").strip() or None,
        "password": (password or "").strip() or None,
        "proxy_country": (proxy_country or "").strip() or None,
        "proxy_ip": (proxy_ip or "").strip() or None,
        "proxy_used": (proxy_used or "").strip() or None,
        "proxy_score": (proxy_score or "").strip() or None,
        "raw_success": text[:5000],
    }


def merge_pair(pipe: dict, success: dict) -> dict:
    return {
        "email": pipe["email"],
        "name": success.get("name"),
        "password": success.get("password") or pipe.get("pipe_password"),
        "pipe_password": pipe.get("pipe_password"),
        "cookie": pipe.get("cookie"),
        "uuid": pipe.get("uuid"),
        "proxy_country": success.get("proxy_country"),
        "proxy_ip": success.get("proxy_ip"),
        "proxy_used": success.get("proxy_used"),
        "proxy_score": success.get("proxy_score"),
        "raw_pipe": pipe.get("raw_pipe"),
        "raw_success": success.get("raw_success"),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }




def split_message_blocks(text: str) -> list[str]:
    """Split bulk paste into chunks (by blank lines or pipe-looking lines)."""
    text = (text or "").strip()
    if not text:
        return []
    # Keep whole text as one unit for line-based pipe scan; also split success cards
    return [text]


def extract_all_pipes(text: str) -> list[dict]:
    """Find every pipe line in text (bulk-safe)."""
    found = []
    seen = set()
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or "|" not in line or "@" not in line:
            continue
        p = parse_pipe(line)
        if not p:
            continue
        em = p["email"].lower()
        if em in seen:
            continue
        seen.add(em)
        found.append(p)
    return found


def extract_all_success(text: str) -> list[dict]:
    """Find every success card block in text (bulk-safe)."""
    found = []
    seen = set()
    # Split on common card headers / double newlines
    chunks = re.split(
        r"(?=(?:🎆|🎉)?\s*Amazon Account Created)|(?=\n\s*\n)",
        text or "",
        flags=re.I,
    )
    if len(chunks) <= 1:
        chunks = [text]
    for chunk in chunks:
        chunk = (chunk or "").strip()
        if not chunk or "email:" not in chunk.lower():
            continue
        s = parse_success_card(chunk)
        if not s:
            continue
        em = s["email"].lower()
        if em in seen:
            continue
        seen.add(em)
        found.append(s)
    # Fallback: whole text one card
    if not found:
        s = parse_success_card(text)
        if s:
            found.append(s)
    return found


def try_bulk_process(uid: int, text: str) -> dict | None:
    """
    If message contains 2+ pipes, 2+ success, or mix of both for multiple emails,
    match by email and save. Returns summary dict or None if not bulk.
    """
    pipes = extract_all_pipes(text)
    successes = extract_all_success(text)

    # Also merge with existing pending half
    pend = load_pending(uid)
    half = pend.get("half")
    if half:
        if half.get("type") == "pipe":
            if not any(p["email"] == half["email"] for p in pipes):
                pipes.append(half)
        elif half.get("type") == "success":
            if not any(s["email"] == half["email"] for s in successes):
                successes.append(half)

    pipe_map = {p["email"].lower(): p for p in pipes}
    succ_map = {s["email"].lower(): s for s in successes}

    # Single half only → not bulk
    if len(pipe_map) + len(succ_map) <= 1 and not (pipe_map and succ_map):
        return None
    # One pipe + one success same email is normal pair — allow as bulk of 1
    if len(pipe_map) <= 1 and len(succ_map) <= 1 and not (pipe_map and succ_map and set(pipe_map) == set(succ_map)):
        if not (len(pipes) >= 2 or len(successes) >= 2 or (pipes and successes)):
            return None

    matched = sorted(set(pipe_map) & set(succ_map))
    only_pipe = sorted(set(pipe_map) - set(succ_map))
    only_succ = sorted(set(succ_map) - set(pipe_map))

    saved = []
    for em in matched:
        account = merge_pair(pipe_map[em], succ_map[em])
        save_complete(uid, account)
        saved.append(em)

    # Pending: if exactly one leftover half total, keep it; else store multi pending list
    leftover_pipes = [pipe_map[e] for e in only_pipe]
    leftover_succ = [succ_map[e] for e in only_succ]
    if len(leftover_pipes) + len(leftover_succ) == 1:
        half = leftover_pipes[0] if leftover_pipes else leftover_succ[0]
        save_pending(uid, {"half": half})
    elif leftover_pipes or leftover_succ:
        # keep all leftovers as multi-pending
        save_pending(uid, {
            "multi_pipes": {p["email"]: p for p in leftover_pipes},
            "multi_success": {s["email"]: s for s in leftover_succ},
        })
    else:
        save_pending(uid, {})

    total = len(load_db(uid).get("accounts") or {})
    return {
        "saved": saved,
        "only_pipe": only_pipe,
        "only_succ": only_succ,
        "total": total,
    }



def accounts_newest_first(accounts: dict) -> list:
    items = list(accounts.items())

    def sort_key(item):
        a = item[1] or {}
        return a.get("completed_at") or a.get("created_at") or a.get("updated_at") or ""

    items.sort(key=sort_key, reverse=True)
    return items


def build_export_txt(ordered: list) -> str:
    lines = []
    n = len(ordered)
    lines.append("=" * 60)
    lines.append("AMAZON ACCOUNTS EXPORT")
    lines.append(
        f"Generated (UTC): {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}"
    )
    lines.append(f"Accounts in this file: {n}")
    lines.append("=" * 60)
    lines.append("")

    for i, (_email, a) in enumerate(ordered, 1):
        a = a or {}
        lines.append("=" * 60)
        lines.append(f"ACCOUNT #{i}")
        lines.append("=" * 60)
        lines.append("")
        pipe = (a.get("raw_pipe") or "").strip()
        if pipe:
            lines.append(pipe)
        else:
            lines.append(
                "|".join(
                    [
                        a.get("email") or "",
                        a.get("pipe_password") or a.get("password") or "",
                        a.get("cookie") or "",
                        a.get("uuid") or "",
                    ]
                )
            )
        lines.append("")
        success = (a.get("raw_success") or "").strip()
        if success:
            lines.append(success)
        else:
            lines.append("🎆 Amazon Account Created Successfully!")
            lines.append("")
            lines.append(f"📧 Email: {a.get('email') or ''}")
            lines.append(f"👤 Name: {a.get('name') or ''}")
            lines.append(f"🔒 Password: {a.get('password') or ''}")
            lines.append("")
            if a.get("proxy_country"):
                lines.append(f"🌍 Proxy Country: {a.get('proxy_country')}")
            if a.get("proxy_ip"):
                lines.append(f"🌐 Proxy Exit IP: {a.get('proxy_ip')}")
            if a.get("proxy_used"):
                lines.append(f"🕸 Proxy Used: {a.get('proxy_used')}")
            if a.get("proxy_score"):
                lines.append(f"📊 Proxy Score: {a.get('proxy_score')}")
            lines.append("")
            lines.append("🎉 Your Amazon account is ready!")
        lines.append("")
        lines.append("")

    lines.append("=" * 60)
    lines.append("END OF EXPORT")
    lines.append("=" * 60)
    return "\n".join(lines) + "\n"


# ── handlers ────────────────────────────────────────────────────────────
async def guard(update: Update) -> bool:
    user = update.effective_user
    uid = user.id if user else None
    if uid and not is_admin(uid):
        # pending @username invite?
        uname = (user.username or "") if user else ""
        if claim_pending_by_user(int(uid), uname):
            if update.effective_message:
                await update.effective_message.reply_html(
                    "✅ <b>Admin access granted</b> (pending invite).\n"
                    "Your database is private and empty — not shared."
                )
            return True
        if update.effective_message:
            await update.effective_message.reply_text("⛔ Admin only.")
        return False
    return bool(uid)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    uid = update.effective_user.id
    extra = ""
    if is_primary(uid):
        extra = (
            "\n<b>Primary admin</b>\n"
            "/addadmin @username — grant access\n"
            "/deladmin @username — revoke\n"
            "/admins — list admins\n"
        )
    await update.effective_message.reply_html(
        "<b>Amazon Account Manager</b>\n"
        "<i>Your data is private — not shared with other admins.</i>\n\n"
        "<b>How to add 1 account</b> (both required, same email):\n"
        "1️⃣ Send pipe line:\n"
        "<code>email|pass|cookie|uuid</code>\n"
        "2️⃣ Then success card for the <b>same email</b>\n\n"
        "<b>Commands</b>\n"
        "/count — your complete accounts\n"
        "/list — short list\n"
        "/pending — waiting half-message\n"
        "/give — export all .txt + clear yours\n"
        "/give 5 — last 5 only\n"
        "/clear — wipe your DB only\n"
        "/cancel — drop pending half"
        + extra
    )


async def cmd_admins(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    lines = ["<b>Admins</b>\n"]
    for pid in sorted(PRIMARY_ADMINS):
        lines.append(f"• <code>{pid}</code> (primary)")
    data = _load_admins_file()
    for k, v in sorted((data.get("admins") or {}).items(), key=lambda x: x[0]):
        try:
            i = int(k)
        except Exception:
            continue
        if i in PRIMARY_ADMINS:
            continue
        un = (v or {}).get("username")
        tag = f" @{un}" if un else ""
        lines.append(f"• <code>{i}</code>{tag}")
    data2 = _load_admins_file()
    pend = data2.get("pending_usernames") or {}
    if pend:
        lines.append("\n<b>Pending (waiting /start)</b>")
        for u in sorted(pend.keys()):
            lines.append(f"• @{u}")
    await update.effective_message.reply_html("\n".join(lines))


async def cmd_addadmin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    uid = update.effective_user.id
    if not is_primary(uid):
        await update.effective_message.reply_text("⛔ Only primary admin can add admins.")
        return

    src = getattr(update.effective_message, "forward_from", None)
    if src and not context.args:
        target_id = int(src.id)
        username = (src.username or "").lower() or None
        if target_id in PRIMARY_ADMINS or target_id in all_admin_ids():
            await update.effective_message.reply_text("Already admin.")
            return
        register_admin(target_id, username)
        user_dir(target_id)
        await update.effective_message.reply_html(
            f"✅ Admin added from forward\n"
            f"ID: <code>{target_id}</code>\n"
            f"User: @{username or '—'}\n"
            f"Private empty DB created."
        )
        return

    if not context.args:
        await update.effective_message.reply_html(
            "Usage:\n"
            "<code>/addadmin @username</code>\n"
            "<code>/addadmin 123456789</code>\n"
            "Or forward a message from the user and send <code>/addadmin</code>"
        )
        return

    raw = context.args[0].strip()
    target_id = None
    username = None

    if raw.isdigit():
        target_id = int(raw)
    else:
        username = raw.lstrip("@").lower()
        try:
            chat = await context.bot.get_chat(f"@{username}")
            target_id = int(chat.id)
            username = (chat.username or username).lower()
        except Exception:
            add_pending_username(username, uid)
            await update.effective_message.reply_html(
                f"⏳ <b>@{username}</b> not visible to the bot yet.\n\n"
                f"Pending invite saved.\n"
                f"Tell them to open the bot and press <b>/start</b>.\n"
                f"They become admin automatically.\n\n"
                f"Or use numeric ID: <code>/addadmin 123456789</code>\n"
                f"Or forward their message → <code>/addadmin</code>"
            )
            return

    if target_id in PRIMARY_ADMINS or target_id in all_admin_ids():
        await update.effective_message.reply_text("Already admin.")
        return
    register_admin(target_id, username)
    user_dir(target_id)
    await update.effective_message.reply_html(
        f"✅ Admin added\n"
        f"ID: <code>{target_id}</code>\n"
        f"User: @{username or '—'}\n"
        f"They get their <b>own empty database</b>."
    )


async def cmd_deladmin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    uid = update.effective_user.id
    if not is_primary(uid):
        await update.effective_message.reply_text("⛔ Only primary admin can remove admins.")
        return
    if not context.args:
        await update.effective_message.reply_html(
            "Usage: <code>/deladmin @username</code> or <code>/deladmin 123456789</code>"
        )
        return
    raw = context.args[0].strip()
    target_id = None
    if raw.isdigit():
        target_id = int(raw)
    else:
        uname = raw.lstrip("@").lower()
        data = _load_admins_file()
        if uname in (data.get("usernames") or {}):
            target_id = int(data["usernames"][uname])
        else:
            try:
                chat = await context.bot.get_chat(f"@{uname}")
                target_id = int(chat.id)
            except Exception:
                await update.effective_message.reply_text("User not found.")
                return
    if target_id in PRIMARY_ADMINS:
        await update.effective_message.reply_text("Cannot remove primary admin.")
        return
    if remove_admin(target_id):
        await update.effective_message.reply_html(
            f"✅ Removed admin <code>{target_id}</code>\n"
            f"(Their stored accounts stay on disk under data/users/{target_id}/ but they cannot access the bot.)"
        )
    else:
        await update.effective_message.reply_text("Not an admin / already removed.")


async def cmd_count(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    uid = update.effective_user.id
    n = len(load_db(uid).get("accounts") or {})
    pend = load_pending(uid)
    waiting = "yes" if pend.get("half") else "no"
    await update.effective_message.reply_text(
        f"📦 Your complete accounts: {n}\n"
        f"⏳ Pending half (you): {waiting}\n"
        f"(Private DB — not shared)"
    )


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    uid = update.effective_user.id
    accounts = load_db(uid).get("accounts") or {}
    if not accounts:
        await update.effective_message.reply_text("No complete accounts in your private store.")
        return
    lines = [f"📋 Your accounts: {len(accounts)}\n"]
    for i, email in enumerate(sorted(accounts.keys()), 1):
        a = accounts[email]
        lines.append(f"{i}. {email} · {a.get('name') or '-'}")
    text = "\n".join(lines)
    if len(text) > 3500:
        text = text[:3400] + "\n… (truncated, use /give)"
    await update.effective_message.reply_text(text)


async def cmd_pending(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    uid = update.effective_user.id
    p = (load_pending(uid) or {}).get("half")
    if not p:
        await update.effective_message.reply_text("No pending half-message.")
        return
    await update.effective_message.reply_html(
        f"⏳ Pending <b>{p.get('type')}</b>\n"
        f"Email: <code>{p.get('email')}</code>\n"
        f"Send the other half with the <b>same email</b> to complete."
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    uid = update.effective_user.id
    pend = load_pending(uid)
    if pend.get("half") or pend.get("multi_pipes") or pend.get("multi_success"):
        n = len(pend.get("multi_pipes") or {}) + len(pend.get("multi_success") or {})
        if pend.get("half"):
            n += 1
        save_pending(uid, {})
        await update.effective_message.reply_text(f"❌ Cleared pending ({n}).")
    else:
        await update.effective_message.reply_text("Nothing pending.")


async def cmd_give(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    uid = update.effective_user.id
    db = load_db(uid)
    accounts = db.get("accounts") or {}
    if not accounts:
        await update.effective_message.reply_text(
            "Nothing to export — no complete accounts in your store."
        )
        return

    total = len(accounts)
    ordered_all = accounts_newest_first(accounts)

    limit = None
    if context.args:
        raw = context.args[0].strip()
        if not raw.isdigit() or int(raw) <= 0:
            await update.effective_message.reply_html(
                "Usage:\n"
                "<code>/give</code> — export <b>all yours</b>, clear yours\n"
                "<code>/give 5</code> — last 5 only"
            )
            return
        limit = int(raw)

    if limit is None:
        ordered = ordered_all
        take = total
    else:
        take = min(limit, total)
        ordered = ordered_all[:take]

    body = build_export_txt(ordered)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"amazon_accounts_last{take}_{stamp}.txt" if limit else f"amazon_accounts_all_{stamp}.txt"
    path = user_dir(uid) / filename
    path.write_text(body, encoding="utf-8")

    for email, _ in ordered:
        db["accounts"].pop(email, None)
    remaining = len(db["accounts"])
    save_db(uid, db)

    with path.open("rb") as f:
        await update.effective_message.reply_document(
            document=InputFile(f, filename=filename),
            caption=(
                f"✅ Exported <b>{take}</b> (yours only)\n"
                f"🗑 Removed from your DB\n"
                f"📦 Remaining: <b>{remaining}</b>"
            ),
            parse_mode="HTML",
        )
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass


async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    uid = update.effective_user.id
    n = clear_db(uid)
    await update.effective_message.reply_text(
        f"🗑 Cleared {n} account(s) from <b>your</b> private DB only."
    )


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    text = (update.effective_message.text or "").strip()
    if not text:
        return

    uid = update.effective_user.id
    async with _lock_for(uid):
        await _on_text_locked(uid, update, text)


async def _on_text_locked(uid: int, update: Update, text: str) -> None:
    # ── Bulk path: multiple pipes / success cards in one message ──
    mail_combos = extract_all_mail_combos(text)
    # New 4/5-field Graph format → save complete accounts immediately
    if mail_combos and not extract_all_success(text):
        # if any line looks like mail combo, treat batch as mail combos
        pipes_try = extract_all_pipes(text)
        # Prefer mail_combo when refresh-like token present
        if mail_combos:
            saved, skipped = [], []
            db = load_db(uid)
            already = set((db.get("accounts") or {}).keys())
            for c in mail_combos:
                em = c["email"]
                if em in already:
                    skipped.append(em)
                    continue
                account = {
                    "email": em,
                    "name": None,
                    "password": c.get("password"),
                    "pipe_password": c.get("password"),
                    "cookie": "",
                    "uuid": c.get("uuid") or c.get("client_id") or "",
                    "refresh_token": c.get("refresh_token"),
                    "client_id": c.get("client_id"),
                    "extra_email": c.get("extra_email") or "",
                    "raw_pipe": c.get("raw_pipe"),
                    "raw_success": "",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
                save_complete(uid, account)
                saved.append(em)
            total = len(load_db(uid).get("accounts") or {})
            lines = [
                f"✅ <b>Mail-combo saved</b>",
                f"Saved: <b>{len(saved)}</b>",
                f"📦 Your total: <b>{total}</b>",
            ]
            if skipped:
                lines.append(f"⏭ Already had: <b>{len(skipped)}</b>")
            if saved:
                lines.append("\n".join(f"• <code>{e}</code>" for e in saved[:20]))
            await update.effective_message.reply_html("\n".join(lines))
            return
    pipes = extract_all_pipes(text)
    successes = extract_all_success(text)
    multi_hint = len(pipes) >= 2 or len(successes) >= 2 or (len(pipes) >= 1 and len(successes) >= 1)

    pend = load_pending(uid)
    if pend.get("multi_pipes") or pend.get("multi_success"):
        for em, p in (pend.get("multi_pipes") or {}).items():
            if em not in {x["email"] for x in pipes}:
                pipes.append(p)
        for em, s in (pend.get("multi_success") or {}).items():
            if em not in {x["email"] for x in successes}:
                successes.append(s)
        multi_hint = True

    if multi_hint and (pipes or successes):
        pipe_map = {p["email"].lower(): p for p in pipes}
        succ_map = {s["email"].lower(): s for s in successes}
        half = pend.get("half")
        if half:
            em = half["email"].lower()
            if half["type"] == "pipe" and em not in pipe_map:
                pipe_map[em] = half
            elif half["type"] == "success" and em not in succ_map:
                succ_map[em] = half

        matched = sorted(set(pipe_map) & set(succ_map))
        only_pipe = sorted(set(pipe_map) - set(succ_map))
        only_succ = sorted(set(succ_map) - set(pipe_map))

        # skip emails already complete
        db = load_db(uid)
        already = set((db.get("accounts") or {}).keys())
        matched = [e for e in matched if e not in already]
        only_pipe = [e for e in only_pipe if e not in already]
        only_succ = [e for e in only_succ if e not in already]
        skipped = sorted(set(pipe_map) | set(succ_map)) 
        skipped = [e for e in skipped if e in already]

        saved = []
        for em in matched:
            try:
                account = merge_pair(pipe_map[em], succ_map[em])
                save_complete(uid, account)
                saved.append(em)
            except Exception:
                log.exception("save %s", em)

        if only_pipe or only_succ:
            save_pending(uid, {
                "multi_pipes": {e: pipe_map[e] for e in only_pipe},
                "multi_success": {e: succ_map[e] for e in only_succ},
            })
        else:
            save_pending(uid, {})

        total = len(load_db(uid).get("accounts") or {})
        lines = [
            f"✅ <b>Bulk done</b>",
            f"Saved: <b>{len(saved)}</b>",
            f"📦 Your total: <b>{total}</b>",
        ]
        if skipped:
            lines.append(f"⏭ Already saved (skipped): <b>{len(skipped)}</b>")
        if saved:
            show = saved[:15]
            lines.append("Complete:\n" + "\n".join(f"• <code>{e}</code>" for e in show))
            if len(saved) > 15:
                lines.append(f"… +{len(saved)-15} more")
        if only_pipe:
            lines.append(
                f"\n⏳ Waiting success card ({len(only_pipe)}):\n"
                + "\n".join(f"• <code>{e}</code>" for e in only_pipe[:10])
            )
        if only_succ:
            lines.append(
                f"\n⏳ Waiting pipe line ({len(only_succ)}):\n"
                + "\n".join(f"• <code>{e}</code>" for e in only_succ[:10])
            )
        if only_pipe or only_succ:
            lines.append("\nSend the missing halves (same emails) to finish. /cancel clears pending.")
        await update.effective_message.reply_html("\n".join(lines))
        return

    # ── Single message path ──
    pipe = parse_pipe(text) if len(text.splitlines()) <= 3 else (pipes[0] if len(pipes) == 1 else parse_pipe(text))
    success = None if pipe else (successes[0] if len(successes) == 1 else parse_success_card(text))
    if not pipe and not success:
        pipe = parse_pipe(text)
        success = None if pipe else parse_success_card(text)
    if not pipe and not success:
        await update.effective_message.reply_text(
            "❓ Not recognized.\n\n"
            "Single:\n"
            "email|pass|cookie|uuid\n"
            "+ success card (same email)\n\n"
            "Bulk: paste many pipes + cards — matched by email."
        )
        return

    incoming = pipe or success
    em = incoming["email"].lower()
    db = load_db(uid)
    if em in (db.get("accounts") or {}):
        await update.effective_message.reply_html(
            f"⏭ <b>Already saved</b>\n<code>{em}</code>\n"
            f"📦 Your total: <b>{len(db.get('accounts') or {})}</b>\n"
            f"No need to send again. Use /give to export."
        )
        # clear stale pending for this email
        pend_all = load_pending(uid)
        half = pend_all.get("half")
        if half and half.get("email", "").lower() == em:
            save_pending(uid, {})
        mp = dict(pend_all.get("multi_pipes") or {})
        ms = dict(pend_all.get("multi_success") or {})
        if em in mp or em in ms:
            mp.pop(em, None)
            ms.pop(em, None)
            save_pending(uid, {"multi_pipes": mp, "multi_success": ms} if (mp or ms) else {})
        return

    pend_all = load_pending(uid)
    pending = pend_all.get("half")

    if pend_all.get("multi_pipes") or pend_all.get("multi_success"):
        mp = dict(pend_all.get("multi_pipes") or {})
        ms = dict(pend_all.get("multi_success") or {})
        if incoming["type"] == "success" and em in mp:
            account = merge_pair(mp.pop(em), incoming)
            save_complete(uid, account)
            save_pending(uid, {"multi_pipes": mp, "multi_success": ms} if (mp or ms) else {})
            total = len(load_db(uid).get("accounts") or {})
            left = len(mp) + len(ms)
            await update.effective_message.reply_html(
                f"✅ Saved <code>{em}</code>\n📦 Total: <b>{total}</b>\n⏳ Still pending halves: <b>{left}</b>"
            )
            return
        if incoming["type"] == "pipe" and em in ms:
            account = merge_pair(incoming, ms.pop(em))
            save_complete(uid, account)
            save_pending(uid, {"multi_pipes": mp, "multi_success": ms} if (mp or ms) else {})
            total = len(load_db(uid).get("accounts") or {})
            left = len(mp) + len(ms)
            await update.effective_message.reply_html(
                f"✅ Saved <code>{em}</code>\n📦 Total: <b>{total}</b>\n⏳ Still pending halves: <b>{left}</b>"
            )
            return
        if incoming["type"] == "pipe":
            mp[em] = incoming
        else:
            ms[em] = incoming
        save_pending(uid, {"multi_pipes": mp, "multi_success": ms})
        await update.effective_message.reply_html(
            f"⏳ Queued <b>{incoming['type']}</b> <code>{em}</code>\n"
            f"Pending pipes: <b>{len(mp)}</b> · success: <b>{len(ms)}</b>\n"
            f"Send matching halves to complete."
        )
        return

    if not pending:
        save_pending(uid, {"half": incoming})
        other = "success card" if incoming["type"] == "pipe" else "pipe line (email|pass|cookie|uuid)"
        await update.effective_message.reply_html(
            f"⏳ Got <b>{incoming['type']}</b> for <code>{incoming['email']}</code>\n"
            f"Send the <b>{other}</b> (same email).\n"
            f"Or paste <b>bulk</b> pipes + cards together.\n"
            f"/cancel to drop."
        )
        return

    if pending["type"] == incoming["type"]:
        save_pending(uid, {"half": incoming})
        await update.effective_message.reply_html(
            f"⏳ Updated pending <b>{incoming['type']}</b>\n"
            f"Email: <code>{incoming['email']}</code>"
        )
        return

    if pending["email"].lower() != incoming["email"].lower():
        mp, ms = {}, {}
        if pending["type"] == "pipe":
            mp[pending["email"].lower()] = pending
        else:
            ms[pending["email"].lower()] = pending
        if incoming["type"] == "pipe":
            mp[incoming["email"].lower()] = incoming
        else:
            ms[incoming["email"].lower()] = incoming
        saved = []
        for em2 in list(set(mp) & set(ms)):
            if em2 in (load_db(uid).get("accounts") or {}):
                mp.pop(em2, None)
                ms.pop(em2, None)
                continue
            account = merge_pair(mp.pop(em2), ms.pop(em2))
            save_complete(uid, account)
            saved.append(em2)
        save_pending(uid, {"multi_pipes": mp, "multi_success": ms} if (mp or ms) else {})
        total = len(load_db(uid).get("accounts") or {})
        msg = []
        if saved:
            msg.append(f"✅ Saved: <b>{len(saved)}</b>\n" + "\n".join(f"• <code>{e}</code>" for e in saved))
        if mp or ms:
            msg.append(
                f"⏳ Queued — pipes: <b>{len(mp)}</b> success: <b>{len(ms)}</b>\n"
                "Send matching halves (no need same order)."
            )
        msg.append(f"📦 Total: <b>{total}</b>")
        await update.effective_message.reply_html("\n".join(msg))
        return

    if pending["type"] == "pipe":
        account = merge_pair(pending, incoming)
    else:
        account = merge_pair(incoming, pending)

    email = save_complete(uid, account)
    save_pending(uid, {})
    total = len(load_db(uid).get("accounts") or {})
    await update.effective_message.reply_html(
        f"✅ <b>Account complete</b>\n"
        f"📧 <code>{email}</code>\n"
        f"👤 {account.get('name') or '—'}\n"
        f"📦 Your total: <b>{total}</b>"
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Handler error", exc_info=context.error)


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Set BOT_TOKEN in .env")
    if not PRIMARY_ADMINS:
        raise SystemExit("Set ADMIN_IDS in .env (comma-separated Telegram user ids)")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    migrate_legacy_shared_db()
    for pid in PRIMARY_ADMINS:
        register_admin(pid, None)
        user_dir(pid)

    app = Application.builder().token(BOT_TOKEN).concurrent_updates(False).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("count", cmd_count))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("pending", cmd_pending))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("give", cmd_give))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("admins", cmd_admins))
    app.add_handler(CommandHandler("addadmin", cmd_addadmin))
    app.add_handler(CommandHandler("deladmin", cmd_deladmin))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)

    log.info("Amazon Account Manager starting (primary=%s)", PRIMARY_ADMINS)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
