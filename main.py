import asyncio
import functools
import json
import logging
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import cv2
import numpy as np
import psycopg
from playwright.async_api import Browser, BrowserContext, Page, async_playwright
from rapidocr_onnxruntime import RapidOCR
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telethon import TelegramClient, events, utils
from telethon.errors import AuthKeyDuplicatedError, SessionPasswordNeededError, UserAlreadyParticipantError
from telethon.sessions import StringSession
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
from telethon.tl.types import MessageEntitySpoiler

# ==============================================================================
# CẤU HÌNH (đặt qua biến môi trường, KHÔNG ghi token vào code)
# Nhóm theo dõi KHÔNG còn nằm trong code: thêm/sửa/xóa trực tiếp trong bot (nút "Nhóm theo dõi").
# Bot hỗ trợ 2 game: 8KBET (quét ảnh/video/chữ) và V79 (code 6 ký tự nằm trong chữ ẩn/spoiler).
# ==============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "9220244280"))
TARGET_URL = os.getenv("TARGET_URL", "https://code8k8k.vip/")        # trang nhập code 8KBET
V79_URL = os.getenv("V79_URL", "https://v79code.com/")               # trang nhập code V79
NUM_TABS = int(os.getenv("NUM_TABS", "12"))                          # số tab 8KBET
NUM_TABS_V79 = int(os.getenv("NUM_TABS_V79", "4"))                   # số tab V79
V79_REFRESH_SEC = int(os.getenv("V79_REFRESH_SEC", "300"))           # V79: cứ N giây tải lại các tab đang rảnh để Cloudflare xác minh mới (0 = tắt)
GAMES = {"8k": "8KBET", "v79": "V79"}

# Video: bot tải dần từng đoạn xuống đĩa (không giữ video trong RAM), cứ có thêm dữ liệu là
# chụp khung hình để quét code ngay.
VIDEO_SAMPLE_SEC = float(os.getenv("VIDEO_SAMPLE_SEC", "0.5"))     # cách nhau bao lâu chụp 1 khung
VIDEO_IDLE_FRAMES = int(os.getenv("VIDEO_IDLE_FRAMES", "6"))       # đã có code + N khung liên tiếp không ra code mới -> dừng tải
VIDEO_MIN_GROW = int(os.getenv("VIDEO_MIN_GROW", str(300 * 1024))) # tải thêm ngần này byte mới chụp thêm
VIDEO_CHUNK = 512 * 1024                                           # kích thước mỗi lần tải (phải là ước của 1MB)

_headless_env = os.getenv("HEADLESS_BROWSER", "").strip().lower()
if _headless_env in ("true", "false"):
    HEADLESS_BROWSER = _headless_env == "true"
else:
    HEADLESS_BROWSER = os.name == "posix" and not os.getenv("DISPLAY") and os.uname().sysname != "Darwin"

DATABASE_URL = os.getenv("DATABASE_URL", "")
SQLITE_FALLBACK_PATH = os.path.abspath("./bot_data/fallback_local.db")

os.makedirs(os.path.abspath("./bot_data"), exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("CodeScannerBotPG")

# ------------------------------------------------------------------------------
# ĐỊNH DẠNG CODE 8KBET: ĐÚNG 8 KÝ TỰ, CHỈ CHỮ + SỐ (phân biệt hoa/thường), KHÔNG dấu/ký tự đặc biệt.
# Code của 8KBet bắt đầu bằng "8K" + 6 ký tự (vd 8KJyaid0). OCR hay đọc nhầm 8K thành BK/8k nên
# cho phép khi nhận diện rồi chuẩn hóa về "8K". Nếu sau này đổi định dạng thì sửa 2 dòng dưới.
# ------------------------------------------------------------------------------
CODE_FUZZY = re.compile(r"[8B][Kk][A-Za-z0-9]{6}")                                  # dùng cho kết quả OCR
CODE_EXACT = re.compile(r"(?<![A-Za-z0-9])8[Kk][A-Za-z0-9]{6}(?![A-Za-z0-9])")      # dùng cho tin nhắn chữ

SUCCESS_KEYWORDS = [
    "thành công", "thanh cong", "success", "chúc mừng", "nhận được", "đã được cộng",
]
FAIL_KEYWORDS = [
    "thất bại", "that bai", "không tồn tại", "khong ton tai", "hết hạn", "het han",
    "đã sử dụng", "da su dung", "đã được sử dụng", "không hợp lệ", "khong hop le",
    "sai code", "không đúng", "lỗi", "đã hết", "đã nhận rồi", "không đủ",
    "failed", "invalid", "expired", "error",
]
ACCOUNT_ISSUE_KEYWORDS = [
    "tài khoản không", "tai khoan khong", "tài khoản chưa", "tài khoản đã",
    "tài khoản này", "không tìm thấy tài khoản", "sai tài khoản", "tài khoản sai",
    "lỗi tài khoản", "kiểm tra tài khoản", "kiem tra tai khoan", "loi tai khoan",
]


def classify_result(note: str) -> str:
    """Trả về: success | fail | bad_account | error"""
    if not note:
        return "error"
    t = note.lower()
    if any(k in t for k in ACCOUNT_ISSUE_KEYWORDS):
        return "bad_account"
    if any(k in t for k in FAIL_KEYWORDS):
        return "fail"
    if any(k in t for k in SUCCESS_KEYWORDS):
        return "success"
    return "error"


_CONF_T1 = ["0Oo", "1lI", "5S", "2Z", "8B"]                               # nhầm chữ/số hay gặp nhất
_CONF_T2 = ["Jj", "Cc", "Kk", "Pp", "Ss", "Uu", "Vv", "Ww", "Xx", "Zz", "Yy"]  # nhầm hoa/thường


def is_wrong_code(note: str) -> bool:
    """Web báo code SAI/không tồn tại (khác với 'đã được sử dụng', 'hết hạn')."""
    t = (note or "").lower()
    return any(k in t for k in ("code sai", "sai code", "sai mã", "mã sai", "không tồn tại", "khong ton tai", "không đúng"))


def _alt_chars(ch: str) -> List[Tuple[str, int]]:
    out: List[Tuple[str, int]] = []
    for g in _CONF_T1:
        if ch in g:
            out += [(c, 1) for c in g if c != ch]
    for g in _CONF_T2:
        if ch in g:
            out += [(c, 2) for c in g if c != ch]
    return out


def code_variants(code: str, limit: int) -> List[str]:
    """Các cách sửa ký tự dễ nhầm (0/O/o, 1/l/I, J/j...) theo thứ tự đáng thử nhất: đổi 1 ký tự trước, rồi đổi 2 ký tự."""
    if limit <= 0 or len(code) < 3:
        return []
    head, tail = code[:2], code[2:]
    singles = sorted((cost, i, c) for i, ch in enumerate(tail) for c, cost in _alt_chars(ch))
    found: Dict[str, Tuple[int, int]] = {}

    def put(v: str, cost: int) -> None:
        v = head + v
        if v != code and v not in found:
            found[v] = (cost, len(found))

    for cost, i, c in singles:
        put(tail[:i] + c + tail[i + 1 :], cost)
    for n, (c1, i1, x1) in enumerate(singles):
        for c2, i2, x2 in singles[n + 1 :]:
            if i1 < i2:
                t = list(tail)
                t[i1], t[i2] = x1, x2
                put("".join(t), c1 + c2 + 1)
            elif i2 < i1:
                t = list(tail)
                t[i1], t[i2] = x1, x2
                put("".join(t), c1 + c2 + 1)
    return [v for v, _ in sorted(found.items(), key=lambda kv: kv[1])][:limit]


def normalize_group_link(text: str) -> Optional[str]:
    """Chấp nhận: https://t.me/abc, t.me/abc, @abc, abc, https://t.me/+HASH (link mời)."""
    t = (text or "").strip()
    if not t:
        return None
    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,}", t):
        return "https://t.me/" + t.lstrip("@")
    if re.match(r"^(t\.me|telegram\.me)/", t):
        return "https://" + t
    if t.startswith("http://") or t.startswith("https://"):
        return t
    return None


# ------------------------------------------------------------------------------
# V79: code gồm ĐÚNG 6 chữ/số, nằm trong chữ ẩn (spoiler) của tin nhắn. Telegram vẫn gửi chữ thật
# trong tin nên bot đọc thẳng, không cần "bấm" để hiện.
# ------------------------------------------------------------------------------
_URL_RE = re.compile(r"https?://\S+|\b[\w-]+\.(?:com|vip|net|org|me|vn|io|site|app)\b", re.I)


def is_v79_text(*texts: str) -> bool:
    return any("v79" in (t or "").lower() for t in texts)


def v79_spoiler_parts(msg) -> List[str]:
    try:
        return [t for _e, t in msg.get_entities_text(MessageEntitySpoiler)]
    except Exception:
        return []


def parse_v79_codes(parts: List[str], text: str) -> List[str]:
    found: List[str] = []
    seen: Set[str] = set()

    def add(tok: str) -> None:
        if tok not in seen:
            seen.add(tok)
            found.append(tok)

    for part in parts:  # ưu tiên chữ ẩn: mọi cụm 6 ký tự đều là code
        for tok in re.split(r"[^A-Za-z0-9]+", part):
            if len(tok) == 6:
                add(tok)
    if found:
        return found
    # Không có chữ ẩn: lấy cụm 6 ký tự IN HOA có cả chữ lẫn số, bỏ qua link/tên miền (HOTV79.COM...)
    clean = _URL_RE.sub(" ", text or "")
    for tok in re.split(r"[^A-Za-z0-9]+", clean):
        if len(tok) == 6 and tok == tok.upper() and re.search(r"\d", tok) and re.search(r"[A-Z]", tok):
            add(tok)
    return found


# ==============================================================================
# LỚP LƯU TRỮ POSTGRESQL / SQLITE
# ==============================================================================
class PostgresStore:
    def __init__(self, database_url: str):
        self.database_url = database_url.strip()
        self.use_pg = bool(self.database_url)
        self._lock = asyncio.Lock()

    def _connect_pg(self):
        url = self.database_url
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://") :]
        return psycopg.connect(url, autocommit=True)

    def _connect_sqlite(self):
        import sqlite3

        conn = sqlite3.connect(SQLITE_FALLBACK_PATH)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db_sync(self) -> None:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS tele_config (
                            id INTEGER PRIMARY KEY,
                            api_id BIGINT NOT NULL,
                            api_hash TEXT NOT NULL,
                            session_string TEXT DEFAULT '',
                            updated_at TIMESTAMPTZ DEFAULT NOW()
                        );
                        """
                    )
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS code_accounts (
                            id SERIAL PRIMARY KEY,
                            account_name TEXT NOT NULL,
                            game TEXT NOT NULL DEFAULT '8k',
                            sort_order INTEGER NOT NULL DEFAULT 0,
                            created_at TIMESTAMPTZ DEFAULT NOW()
                        );
                        """
                    )
                    # Nâng cấp bảng cũ: thêm cột game, đổi ràng buộc duy nhất thành (game, tên TK)
                    cur.execute("ALTER TABLE code_accounts ADD COLUMN IF NOT EXISTS game TEXT NOT NULL DEFAULT '8k';")
                    cur.execute("ALTER TABLE code_accounts DROP CONSTRAINT IF EXISTS code_accounts_account_name_key;")
                    cur.execute(
                        "CREATE UNIQUE INDEX IF NOT EXISTS ux_code_accounts_game_name ON code_accounts (game, account_name);"
                    )
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS scan_logs (
                            id SERIAL PRIMARY KEY,
                            account_name TEXT NOT NULL,
                            code_value TEXT NOT NULL,
                            note_text TEXT NOT NULL,
                            created_at TIMESTAMPTZ DEFAULT NOW()
                        );
                        """
                    )
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS target_groups (
                            id SERIAL PRIMARY KEY,
                            link TEXT UNIQUE NOT NULL,
                            created_at TIMESTAMPTZ DEFAULT NOW()
                        );
                        """
                    )
        else:
            with self._connect_sqlite() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tele_config (
                        id INTEGER PRIMARY KEY,
                        api_id INTEGER NOT NULL,
                        api_hash TEXT NOT NULL,
                        session_string TEXT DEFAULT ''
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS code_accounts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        account_name TEXT NOT NULL,
                        game TEXT NOT NULL DEFAULT '8k',
                        sort_order INTEGER NOT NULL DEFAULT 0,
                        UNIQUE (game, account_name)
                    )
                    """
                )
                try:
                    conn.execute("ALTER TABLE code_accounts ADD COLUMN game TEXT NOT NULL DEFAULT '8k'")
                except Exception:
                    pass
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS scan_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        account_name TEXT NOT NULL,
                        code_value TEXT NOT NULL,
                        note_text TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS target_groups (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        link TEXT UNIQUE NOT NULL
                    )
                    """
                )
                conn.commit()

    # ------------------------------ Telegram config ------------------------------
    def get_tele_config_sync(self) -> Optional[Tuple[int, str, str]]:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT api_id, api_hash, COALESCE(session_string, '') FROM tele_config WHERE id = 1"
                    )
                    row = cur.fetchone()
                    if row:
                        return int(row[0]), str(row[1]), str(row[2])
            return None
        with self._connect_sqlite() as conn:
            row = conn.execute(
                "SELECT api_id, api_hash, COALESCE(session_string, '') AS session_string FROM tele_config WHERE id = 1"
            ).fetchone()
            if row:
                return int(row["api_id"]), str(row["api_hash"]), str(row["session_string"])
        return None

    def upsert_tele_api_sync(self, api_id: int, api_hash: str) -> None:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO tele_config (id, api_id, api_hash, session_string, updated_at)
                        VALUES (1, %s, %s, '', NOW())
                        ON CONFLICT (id) DO UPDATE SET
                            api_id = EXCLUDED.api_id,
                            api_hash = EXCLUDED.api_hash,
                            session_string = '',
                            updated_at = NOW();
                        """,
                        (api_id, api_hash.strip()),
                    )
        else:
            with self._connect_sqlite() as conn:
                conn.execute(
                    """
                    INSERT INTO tele_config (id, api_id, api_hash, session_string)
                    VALUES (1, ?, ?, '')
                    ON CONFLICT(id) DO UPDATE SET
                        api_id = excluded.api_id,
                        api_hash = excluded.api_hash,
                        session_string = ''
                    """,
                    (api_id, api_hash.strip()),
                )
                conn.commit()

    def save_session_string_sync(self, session_string: str) -> None:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE tele_config SET session_string = %s, updated_at = NOW() WHERE id = 1;",
                        (session_string,),
                    )
        else:
            with self._connect_sqlite() as conn:
                conn.execute(
                    "UPDATE tele_config SET session_string = ? WHERE id = 1",
                    (session_string,),
                )
                conn.commit()

    # ------------------------------ Nhóm theo dõi ------------------------------
    def list_groups_sync(self) -> List[Tuple[int, str]]:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT id, link FROM target_groups ORDER BY id ASC;")
                    return [(int(r[0]), str(r[1])) for r in cur.fetchall()]
        with self._connect_sqlite() as conn:
            rows = conn.execute("SELECT id, link FROM target_groups ORDER BY id ASC").fetchall()
            return [(int(r["id"]), str(r["link"])) for r in rows]

    def add_groups_sync(self, links: List[str]) -> List[str]:
        existing = {l for _, l in self.list_groups_sync()}
        added: List[str] = []
        for link in links:
            if link and link not in existing:
                existing.add(link)
                added.append(link)
        if not added:
            return []
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    for link in added:
                        cur.execute(
                            "INSERT INTO target_groups (link) VALUES (%s) ON CONFLICT (link) DO NOTHING;",
                            (link,),
                        )
        else:
            with self._connect_sqlite() as conn:
                for link in added:
                    conn.execute("INSERT OR IGNORE INTO target_groups (link) VALUES (?)", (link,))
                conn.commit()
        return added

    def update_group_sync(self, gid: int, link: str) -> bool:
        """Trả về False nếu link mới trùng với nhóm khác."""
        for other_id, other_link in self.list_groups_sync():
            if other_link == link and other_id != gid:
                return False
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE target_groups SET link = %s WHERE id = %s;", (link, gid))
        else:
            with self._connect_sqlite() as conn:
                conn.execute("UPDATE target_groups SET link = ? WHERE id = ?", (link, gid))
                conn.commit()
        return True

    def remove_group_sync(self, gid: int) -> None:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM target_groups WHERE id = %s;", (gid,))
        else:
            with self._connect_sqlite() as conn:
                conn.execute("DELETE FROM target_groups WHERE id = ?", (gid,))
                conn.commit()

    # ------------------------------ Tài khoản nhập code (theo game) ------------------------------
    def _next_sort_order_sync(self, game: str) -> int:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM code_accounts WHERE game = %s;", (game,)
                    )
                    return int(cur.fetchone()[0])
        with self._connect_sqlite() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM code_accounts WHERE game = ?", (game,)
            ).fetchone()
            return int(row["n"])

    def append_accounts_sync(self, new_accounts: List[str], game: str = "8k") -> Tuple[List[str], List[str]]:
        """Thêm TK mới vào cuối danh sách của game, không xóa TK cũ."""
        existing = self.load_accounts_sync(game)
        existing_set = set(existing)
        added: List[str] = []

        for acc in new_accounts:
            item = acc.strip()
            if item and item not in existing_set:
                existing_set.add(item)
                added.append(item)

        if not added:
            return [], existing

        start_order = self._next_sort_order_sync(game)
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    for offset, acc in enumerate(added):
                        cur.execute(
                            """
                            INSERT INTO code_accounts (account_name, game, sort_order)
                            VALUES (%s, %s, %s)
                            ON CONFLICT DO NOTHING;
                            """,
                            (acc, game, start_order + offset),
                        )
        else:
            with self._connect_sqlite() as conn:
                for offset, acc in enumerate(added):
                    conn.execute(
                        "INSERT OR IGNORE INTO code_accounts (account_name, game, sort_order) VALUES (?, ?, ?)",
                        (acc, game, start_order + offset),
                    )
                conn.commit()

        return added, self.load_accounts_sync(game)

    def remove_account_sync(self, account: str, game: str = "8k") -> None:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM code_accounts WHERE account_name = %s AND game = %s;", (account, game))
        else:
            with self._connect_sqlite() as conn:
                conn.execute("DELETE FROM code_accounts WHERE account_name = ? AND game = ?", (account, game))
                conn.commit()

    def clear_accounts_sync(self, game: str = "8k") -> None:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM code_accounts WHERE game = %s;", (game,))
        else:
            with self._connect_sqlite() as conn:
                conn.execute("DELETE FROM code_accounts WHERE game = ?", (game,))
                conn.commit()

    def load_accounts_sync(self, game: str = "8k") -> List[str]:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT account_name FROM code_accounts WHERE game = %s ORDER BY sort_order ASC, id ASC;",
                        (game,),
                    )
                    return [str(r[0]) for r in cur.fetchall()]
        with self._connect_sqlite() as conn:
            rows = conn.execute(
                "SELECT account_name FROM code_accounts WHERE game = ? ORDER BY sort_order ASC, id ASC", (game,)
            ).fetchall()
            return [str(r["account_name"]) for r in rows]

    def insert_scan_log_sync(self, account: str, code: str, note: str) -> None:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO scan_logs (account_name, code_value, note_text) VALUES (%s, %s, %s);",
                        (account, code, note),
                    )
        else:
            with self._connect_sqlite() as conn:
                conn.execute(
                    "INSERT INTO scan_logs (account_name, code_value, note_text) VALUES (?, ?, ?)",
                    (account, code, note),
                )
                conn.commit()

    def recent_logs_sync(self, n: int) -> List[Tuple[str, str, str]]:
        n = max(1, min(int(n), 30))
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT account_name, code_value, note_text FROM scan_logs ORDER BY id DESC LIMIT %s;", (n,)
                    )
                    return [(str(r[0]), str(r[1]), str(r[2])) for r in cur.fetchall()]
        with self._connect_sqlite() as conn:
            rows = conn.execute(
                "SELECT account_name, code_value, note_text FROM scan_logs ORDER BY id DESC LIMIT ?", (n,)
            ).fetchall()
            return [(str(r["account_name"]), str(r["code_value"]), str(r["note_text"])) for r in rows]

    # ------------------------------ Bản async ------------------------------
    async def recent_logs(self, n: int) -> List[Tuple[str, str, str]]:
        return await asyncio.to_thread(self.recent_logs_sync, n)

    async def init_db(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self.init_db_sync)

    async def get_tele_config(self) -> Optional[Tuple[int, str, str]]:
        return await asyncio.to_thread(self.get_tele_config_sync)

    async def upsert_tele_api(self, api_id: int, api_hash: str) -> None:
        async with self._lock:
            await asyncio.to_thread(self.upsert_tele_api_sync, api_id, api_hash)

    async def save_session_string(self, session_string: str) -> None:
        async with self._lock:
            await asyncio.to_thread(self.save_session_string_sync, session_string)

    async def list_groups(self) -> List[Tuple[int, str]]:
        return await asyncio.to_thread(self.list_groups_sync)

    async def add_groups(self, links: List[str]) -> List[str]:
        async with self._lock:
            return await asyncio.to_thread(self.add_groups_sync, links)

    async def update_group(self, gid: int, link: str) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self.update_group_sync, gid, link)

    async def remove_group(self, gid: int) -> None:
        async with self._lock:
            await asyncio.to_thread(self.remove_group_sync, gid)

    async def append_accounts(self, new_accounts: List[str], game: str = "8k") -> Tuple[List[str], List[str]]:
        async with self._lock:
            return await asyncio.to_thread(self.append_accounts_sync, new_accounts, game)

    async def remove_account(self, account: str, game: str = "8k") -> None:
        async with self._lock:
            await asyncio.to_thread(self.remove_account_sync, account, game)

    async def clear_accounts(self, game: str = "8k") -> None:
        async with self._lock:
            await asyncio.to_thread(self.clear_accounts_sync, game)

    async def load_accounts(self, game: str = "8k") -> List[str]:
        return await asyncio.to_thread(self.load_accounts_sync, game)

    async def insert_scan_log(self, account: str, code: str, note: str) -> None:
        async with self._lock:
            await asyncio.to_thread(self.insert_scan_log_sync, account, code, note)


store = PostgresStore(DATABASE_URL)


# ==============================================================================
# OCR (8KBET): TÌM CODE CHUẨN 8 KÝ TỰ TRONG ẢNH / KHUNG HÌNH VIDEO
# ==============================================================================
OCR_WORKERS = max(1, int(os.getenv("OCR_WORKERS", "2")))      # ít luồng = đỡ tranh CPU trên máy ít nhân
DET_SIDE = int(os.getenv("OCR_DET_SIDE", "960"))                # cạnh dài khi dò vị trí dòng chữ (nhỏ hơn = nhanh hơn)
REC_SIDE = int(os.getenv("OCR_REC_SIDE", "1600"))               # cạnh dài tối đa của ảnh dùng để đọc chữ (đọc ở độ nét cao)
VARIANT_TRIES = int(os.getenv("VARIANT_TRIES", "10"))           # web báo "Mã CODE sai" thì thử tối đa N cách sửa ký tự nhầm (0 = tắt)
_ocr_pool = ThreadPoolExecutor(OCR_WORKERS)
_tls = threading.local()


_det_limit_logged = False


def _set_det_limit(eng: RapidOCR, side: int) -> None:
    """Nếu thư viện cho phép, ép bước dò chữ chạy đúng cỡ `side` (không phóng to thêm). Không được thì bỏ qua."""
    global _det_limit_logged
    ok = False
    try:
        pre = eng.text_det.preprocess_op
        pre.limit_side_len = side
        pre.limit_type = "max"
        ok = True
    except Exception:
        pass
    if not _det_limit_logged:
        _det_limit_logged = True
        logger.info("Ép cỡ dò chữ %dpx: %s", side, "được" if ok else "thư viện không cho chỉnh, dùng mặc định")


def _engine() -> RapidOCR:
    if not hasattr(_tls, "e"):
        _tls.e = RapidOCR()
    return _tls.e


def _alnum(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", s or "")


def extract_codes(text: str) -> Tuple[List[str], bool]:
    """
    Tìm code trong 1 chuỗi OCR: bỏ hết dấu/khoảng trắng/ký tự lạ rồi bắt mẫu 8 ký tự.
    Trả về (danh_sách_code, chính_xác). 'chính_xác' = chuỗi sau khi làm sạch dài đúng 8 ký tự * số code,
    tức không dư ký tự lạ (gạch ngang bị đọc thành l/I...).
    """
    compact = _alnum(text)
    matches = CODE_FUZZY.findall(compact)
    codes = ["8K" + m[2:] for m in matches]
    exact = bool(codes) and len(compact) == 8 * len(codes)
    return codes, exact


def parse_candidate_codes(texts: List[str]) -> List[str]:
    """Dùng cho dòng OCR thô (fallback)."""
    found: List[str] = []
    seen: Set[str] = set()
    for line in texts:
        for c in extract_codes(line)[0]:
            if c not in seen:
                seen.add(c)
                found.append(c)
    return found


def parse_text_codes(texts: List[str]) -> List[str]:
    """Dùng cho tin nhắn chữ: chỉ nhận code đứng riêng, đúng 8 ký tự."""
    found: List[str] = []
    seen: Set[str] = set()
    for line in texts:
        for m in CODE_EXACT.finditer(line):
            c = "8K" + m.group(0)[2:]
            if c not in seen:
                seen.add(c)
                found.append(c)
    return found


def _upscale(img: np.ndarray, min_long: int = 1400, max_factor: float = 4.0) -> np.ndarray:
    h, w = img.shape[:2]
    long_side = max(h, w)
    if long_side >= min_long:
        return img
    factor = min(max_factor, min_long / float(long_side))
    return cv2.resize(img, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC)


def _enhance(img: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
    return cv2.cvtColor(clahe.apply(gray), cv2.COLOR_GRAY2BGR)


def decode_image(data: bytes) -> Optional[np.ndarray]:
    if not data:
        return None
    return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)


def remove_strike(img: np.ndarray) -> np.ndarray:
    """
    Code trong ảnh thường bị gạch ngang giữa chữ (gạch cùng màu chữ), làm OCR đọc sai.
    Tìm các đường ngang dài ở khoảng giữa dòng rồi xóa bằng inpaint.
    """
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape
    if h < 12 or w < 40:
        return img
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (max(15, int(w * 0.5)), 1))
    mask = np.zeros_like(gray)
    for flag in (cv2.THRESH_BINARY, cv2.THRESH_BINARY_INV):
        _, b = cv2.threshold(gray, 0, 255, flag | cv2.THRESH_OTSU)
        mask = cv2.bitwise_or(mask, cv2.morphologyEx(b, cv2.MORPH_OPEN, kernel))
    band = np.zeros_like(mask)
    band[int(h * 0.25) : int(h * 0.80), :] = 255  # gạch nằm ở giữa dòng, bỏ qua viền trên/dưới
    mask = cv2.bitwise_and(mask, band)
    if cv2.countNonZero(mask) == 0:
        return img
    mask = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 5)))
    return cv2.inpaint(img, mask, 3, cv2.INPAINT_TELEA)


def _rec(img: np.ndarray) -> Tuple[str, float]:
    """Chỉ chạy bước nhận dạng chữ trên 1 ảnh cắt sẵn 1 dòng."""
    res, _ = _engine()(img, use_det=False, use_cls=False, use_rec=True)
    if not res:
        return "", 0.0
    r = res[0]
    if isinstance(r, (list, tuple)):
        text = str(r[0])
        try:
            conf = float(r[1]) if len(r) > 1 else 0.5
        except (TypeError, ValueError):
            conf = 0.5
        return text, conf
    return str(r), 0.5


def _looks_like_code_line(txt: str) -> bool:
    """Lọc nhanh: chỉ đọc kỹ những dòng có thể là code (bỏ câu chữ dài/ngắn không liên quan)."""
    c = _alnum(txt)
    if 6 <= len(c) <= 12:
        return True
    if len(c) > 10 and CODE_FUZZY.search(c):
        return True  # 1 dòng dính nhiều code
    return False


def _fit(img: np.ndarray, side: int) -> np.ndarray:
    """Đưa ảnh về cỡ vừa đủ cho OCR: thu nhỏ nếu lớn hơn `side`, chỉ phóng to khi ảnh quá nhỏ."""
    h, w = img.shape[:2]
    long_side = max(h, w)
    if long_side > side:
        f = side / float(long_side)
        return cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    if long_side < 640:
        f = min(2.0, 640.0 / float(long_side))
        return cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
    return img


def _pts_of(it) -> Optional[np.ndarray]:
    """Lấy 4 điểm của khung chữ từ 1 phần tử kết quả (có hoặc không kèm chữ)."""
    try:
        first = np.asarray(it[0], dtype=float)
        pts = first if first.ndim == 2 else np.asarray(it, dtype=float)
        return pts if pts.shape == (4, 2) else None
    except Exception:
        return None


def detect_lines(
    img: np.ndarray, det_side: int = DET_SIDE
) -> Tuple[np.ndarray, List[Tuple[Tuple[int, int, int, int], str]]]:
    """
    Bước 1 (nhanh): chỉ DÒ vị trí các dòng chữ trên ảnh nhỏ, chưa đọc chữ.
    Bước 2 (chính xác) nằm ở verify_line: đọc lại từng dòng ứng viên trên ảnh GỐC độ nét cao.
    Trả về (ảnh độ nét cao, [(khung trên ảnh độ nét cao, chữ đọc sơ bộ nếu có)]).
    """
    h0, w0 = img.shape[:2]
    big = img
    if max(h0, w0) > REC_SIDE:
        f = REC_SIDE / float(max(h0, w0))
        big = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    small = _fit(big, det_side)
    sx = big.shape[1] / float(small.shape[1])
    sy = big.shape[0] / float(small.shape[0])

    eng = _engine()
    _set_det_limit(eng, det_side)

    raw: List[Tuple[np.ndarray, str]] = []
    try:
        res, _ = eng(small, use_det=True, use_cls=False, use_rec=False)  # chỉ dò khung, bỏ bước đọc chữ
        for it in res or []:
            pts = _pts_of(it)
            if pts is not None:
                raw.append((pts, ""))
    except Exception:
        raw = []
    if not raw:  # thư viện không hỗ trợ chỉ-dò-khung (hoặc không thấy gì): dò + đọc sơ bộ như thường
        res, _ = eng(small, use_cls=False)
        for it in res or []:
            pts = _pts_of(it)
            txt = str(it[1]) if len(it) > 1 and isinstance(it[1], str) else ""
            if pts is not None and _looks_like_code_line(txt):
                raw.append((pts, txt))

    boxes: List[Tuple[Tuple[int, int, int, int], str, float]] = []
    for pts, txt in raw:
        x0, x1 = float(pts[:, 0].min()) * sx, float(pts[:, 0].max()) * sx
        y0, y1 = float(pts[:, 1].min()) * sy, float(pts[:, 1].max()) * sy
        w, h = x1 - x0, y1 - y0
        if h < 10 or w < 30:
            continue
        if not txt and not (2.5 <= w / h <= 9.5):  # code 8 ký tự là dòng ngắn: loại câu dài / mảnh vụn
            continue
        boxes.append(((int(max(0, x0)), int(max(0, y0)), int(w), int(h)), txt, h))
    if not boxes:
        return big, []

    # Các dòng code thường cùng cỡ chữ: dòng nào có chiều cao gần số đông thì đọc trước
    med = float(np.median([b[2] for b in boxes]))
    boxes.sort(key=lambda b: (0 if extract_codes(b[1])[0] else 1, abs(b[2] - med) / max(med, 1.0), b[0][1]))
    return big, [(box, txt) for box, txt, _ in boxes]


def verify_line(up: np.ndarray, box: Tuple[int, int, int, int], first_text: str) -> List[str]:
    """
    Đọc 1 dòng ở độ nét cao. Bản ĐÃ XÓA GẠCH NGANG được tin nhất (bản còn gạch hay đọc nhầm J->j, 0->o...).
    Hai bản sạch đọc giống nhau thì chốt luôn; khác nhau mới đọc thêm bản gốc rồi bỏ phiếu có trọng số.
    """
    x, y, w, h = box
    p = max(4, int(h * 0.25))
    crop = up[max(0, y - p) : y + h + p, max(0, x - p) : x + w + p]
    if crop is None or crop.size == 0:
        return []
    if crop.shape[0] < 64:
        f = 64.0 / crop.shape[0]
        crop = cv2.resize(crop, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)

    votes: Dict[str, float] = {}
    longest = [len(_alnum(first_text))]

    def vote(text: str, weight: float) -> List[str]:
        codes, exact = extract_codes(text)
        longest.append(len(_alnum(text)))
        for c in codes:
            votes[c] = votes.get(c, 0.0) + weight * (1.0 if exact else 0.5)
        return codes

    vote(first_text, 0.3)
    clean = remove_strike(crop)
    try:
        a = vote(_rec(clean)[0], 1.5)
        b = vote(_rec(_enhance(clean))[0], 1.0)
        if a and a == b:
            return a  # 2 bản sạch đọc giống nhau -> chốt
    except Exception:
        pass
    try:
        vote(_rec(crop)[0], 0.5)
    except Exception:
        pass

    if not votes:
        return []
    k = 1
    if max(longest) >= 16:
        k = min(3, max(longest) // 8)  # 1 dòng dính nhiều code
    ranked = sorted(votes.items(), key=lambda kv: kv[1], reverse=True)
    return [c for c, _ in ranked[:k]]


def ocr_fallback(img: np.ndarray) -> List[str]:
    """Dự phòng khi dò dòng không ra code nào: quét 2 cột bên và bản tăng tương phản."""
    lines: List[str] = []

    def run(im: np.ndarray) -> None:
        if im is None or im.size == 0:
            return
        res, _ = _engine()(im, use_cls=False)
        for item in res or []:
            if len(item) >= 2 and item[1]:
                lines.append(str(item[1]).strip())

    w = img.shape[1]
    for reg in (img[:, : int(w * 0.36)], img[:, int(w * 0.64) :]):
        if reg.size:
            run(_upscale(reg, min_long=1000, max_factor=3.0))
    run(_enhance(_upscale(img, min_long=1200, max_factor=3.0)))
    return parse_candidate_codes(lines)


def warm_up_ocr() -> None:
    """Chạy thử 1 lần trên từng luồng lúc khởi động để lần quét thật không bị chậm do nạp mô hình."""
    try:
        blank = np.full((200, 400, 3), 255, dtype=np.uint8)
        cv2.putText(blank, "8KWARM01", (20, 110), cv2.FONT_HERSHEY_SIMPLEX, 1.5, (0, 0, 0), 3)

        def w(_):
            _engine()(blank, use_cls=False)
            _engine()(blank, use_det=False, use_cls=False, use_rec=True)

        list(_ocr_pool.map(w, range(OCR_WORKERS)))
    except Exception:
        logger.exception("Khởi động OCR lỗi")


def grab_new_frames(path: str, state: dict, final: bool = False) -> List[np.ndarray]:
    """
    Chụp các khung hình MỚI từ file video (kể cả file đang tải dở).
    state lưu vị trí đã chụp tới đâu để lần sau chỉ chụp phần mới; bỏ qua khung gần giống khung trước.
    Nếu video chưa đủ dữ liệu để mở (moov chưa về) thì trả về rỗng, lần sau thử lại.
    """
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        cap.release()
        return []
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        if fps <= 1 or fps > 120:
            fps = 25.0
        step = max(1, int(round(fps * VIDEO_SAMPLE_SEC)))
        start = int(state.get("pos", 0))
        if final:
            start = max(0, start - int(fps))  # khung cuối lần trước có thể mới tải dở, quét lại ~1 giây
        idx = 0
        if start > 0:
            cap.set(cv2.CAP_PROP_POS_FRAMES, start)
            idx = int(cap.get(cv2.CAP_PROP_POS_FRAMES))
        frames: List[np.ndarray] = []
        last_small = state.get("gray")
        while True:
            if not cap.grab():
                break
            if idx % step == 0:
                ok, fr = cap.retrieve()
                if ok and fr is not None and fr.size:
                    small = cv2.resize(cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY), (64, 64))
                    if last_small is None or float(cv2.absdiff(small, last_small).mean()) >= 3.0:
                        frames.append(fr)
                        last_small = small
            idx += 1
        state["pos"] = idx
        state["gray"] = last_small
        return frames
    finally:
        cap.release()


# ==============================================================================
# TRÌNH DUYỆT: 1 trình duyệt dùng chung, mỗi game có bộ tab riêng tới trang nhập code
# ==============================================================================
class BrowserHost:
    """Giữ 1 trình duyệt Chromium dùng chung cho cả 8KBET và V79 (đỡ tốn RAM)."""

    def __init__(self, headless: bool):
        self.headless = headless
        self._playwright = None
        self._browser: Optional[Browser] = None
        self._lock = asyncio.Lock()

    async def get(self) -> Browser:
        async with self._lock:
            if self._browser and not self._browser.is_connected():
                self._browser = None
                if self._playwright:
                    try:
                        await self._playwright.stop()
                    except Exception:
                        pass
                    self._playwright = None
            if not self._browser:
                self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(
                    headless=self.headless,
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                    ],
                )
            return self._browser

    async def close(self) -> None:
        async with self._lock:
            if self._browser:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            if self._playwright:
                try:
                    await self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None


class CodeWebPool:
    # ---------------- 8KBET: nhập code + tài khoản, bấm "kiểm tra code" ----------------
    _JS_8K = """
    ([code, account]) => new Promise(resolve => {
      const inputs = [...document.querySelectorAll('input')]
        .filter(i => !i.type || ['text','tel','search'].includes(i.type));
      const ph = i => (i.placeholder || '').toLowerCase();
      const codeEl = inputs.find(i => ph(i).includes('code') || ph(i).includes('mã')) || inputs[0];
      const accEl  = inputs.find(i => ph(i).includes('tài khoản') || ph(i).includes('account')) || inputs[1];
      const setv = (el, v) => {
        if (!el) return;
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, v);
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
      };
      const popupSel = '.swal2-popup, [role=dialog], .modal.show, .ant-modal-content, .van-dialog, .toast-body';
      const readPopup = () => {
        const p = [...document.querySelectorAll(popupSel)].pop();
        if (!p || (!p.offsetParent && getComputedStyle(p).display === 'none')) return null;
        const t = p.innerText.split('\\n').map(s => s.trim()).filter(s => s && s.toUpperCase() !== 'OK').join(' | ');
        return t || null;
      };
      const closePopup = () => {
        const b = document.querySelector('.swal2-confirm');
        if (b) b.click();
      };
      const go = () => {
        setv(codeEl, code); setv(accEl, account);
        const btn = [...document.querySelectorAll('button, input[type=submit]')]
          .find(b => /kiểm tra code/i.test(b.innerText || b.value || '')) ||
          document.querySelector('button[type=submit]');
        if (btn) btn.click();
        const t0 = performance.now();
        const timer = setInterval(() => {
          const t = readPopup();
          if (t) { clearInterval(timer); closePopup(); resolve(t); }
          else if (performance.now() - t0 > 8000) { clearInterval(timer); resolve(''); }
        }, 10);
      };
      // popup cũ còn sót thì đóng trước, rồi mới nhập
      if (readPopup()) { closePopup(); setTimeout(go, 120); } else go();
    })
    """

    # ---------------- V79: ô "Mã code" + ô "Nhập tài khoản", nút "KIỂM TRA NGAY" ----------------
    _JS_V79 = r"""
    ([code, account]) => new Promise(resolve => {
      const vis = el => !!(el && (el.offsetParent || el.getClientRects().length));
      const norm = s => (s || '').normalize('NFC').trim();
      const inputs = [...document.querySelectorAll('input')]
        .filter(i => (!i.type || ['text','tel','search'].includes(i.type)) && vis(i));
      const ph = i => norm(i.placeholder).toLowerCase();
      const codeEl = inputs.find(i => ph(i).includes('code') || ph(i).includes('mã')) || inputs[0];
      const accEl  = inputs.find(i => i !== codeEl && (ph(i).includes('tài khoản') || ph(i).includes('account')))
                  || inputs.find(i => i !== codeEl);
      const setv = (el, v) => {
        if (!el) return;
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, v);
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
      };
      const popupSel = '.swal2-popup, [role=dialog], [role=alert], .modal.show, .ant-modal-content, .van-dialog, .toast-body, .Toastify__toast, .toast, .notification';
      const lastPopup = () => { const els = [...document.querySelectorAll(popupSel)].filter(vis); return els[els.length - 1] || null; };
      const readPopup = () => {
        const p = lastPopup();
        if (!p) return null;
        const t = p.innerText.split('\n').map(s => s.trim())
          .filter(s => s && !/^(ok|đóng|close|×|x)$/i.test(s)).join(' | ');
        return t || null;
      };
      const closePopup = () => {
        const p = lastPopup();
        const b = document.querySelector('.swal2-confirm') ||
          (p && [...p.querySelectorAll('button')].find(x => /^(ok|đóng|close|xác nhận)$/i.test(norm(x.innerText))));
        if (b) b.click();
      };
      const before = new Set((document.body.innerText || '').split('\n').map(s => s.trim()).filter(Boolean));
      const KEY = /thành công|thất bại|không|sai|hết|đã|lỗi|invalid|success|fail|error|expired|chúc mừng|nhận|tài khoản|mã code/i;
      const readDiff = () => {
        const l = (document.body.innerText || '').split('\n').map(s => s.trim())
          .filter(s => s && !before.has(s) && s.length < 300 && KEY.test(s));
        return l.length ? l.join(' | ') : null;
      };
      const go = () => {
        setv(codeEl, code); setv(accEl, account);
        const cands = [...document.querySelectorAll('button, input[type=submit], [role=button], a, div, span')]
          .filter(e => { const t = norm(e.innerText || e.value); return vis(e) && t.length < 30 && /kiểm tra ngay/i.test(t); });
        const btn = cands.length ? cands[cands.length - 1] : document.querySelector('button[type=submit]');
        if (!btn) { resolve('Không tìm thấy nút KIỂM TRA NGAY'); return; }
        btn.click();
        const t0 = performance.now();
        const timer = setInterval(() => {
          let t = readPopup();
          if (!t && performance.now() - t0 > 1500) t = readDiff();
          if (t) { clearInterval(timer); closePopup(); resolve(t); }
          else if (performance.now() - t0 > 10000) { clearInterval(timer); resolve(''); }
        }, 20);
      };
      if (readPopup()) { closePopup(); setTimeout(go, 150); } else go();
    })
    """

    _TS_TOKEN_JS = """
    () => {
      const has = !!document.querySelector('.cf-turnstile, [name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"]');
      const e = document.querySelector('[name="cf-turnstile-response"]');
      return {has, token: e ? (e.value || '') : ''};
    }
    """

    def __init__(self, url: str, kind: str, num_tabs: int, host: BrowserHost):
        self.url = url
        self.kind = kind
        self.num_tabs = max(1, num_tabs)
        self.host = host
        self._js = self._JS_V79 if kind == "v79" else self._JS_8K
        self._host_name = (urlparse(url).hostname or "").removeprefix("www.")
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._pages: List[Page] = []
        self._lock = asyncio.Lock()
        self._busy: Set[int] = set()                       # tab đang nhập code (không được tải lại)
        self._refresh_task: Optional[asyncio.Task] = None
        self._dialogs: Dict[int, str] = {}                 # nội dung hộp thoại alert() của từng tab
        self._resp: Dict[int, str] = {}                    # phản hồi API gần nhất của từng tab (sau khi bấm kiểm tra)
        self._dbg: Dict[int, str] = {}                     # chữ chẩn đoán khi không bắt được thông báo
        self.notify = None                                 # hàm gửi tin về admin (gắn từ bên ngoài)

    def ready_count(self) -> int:
        return len([p for p in self._pages if not p.is_closed()])

    def _on_site(self, page: Page) -> bool:
        try:
            return (urlparse(page.url).hostname or "").removeprefix("www.") == self._host_name
        except Exception:
            return False

    async def _goto_site(self, page: Page) -> None:
        try:
            if page.is_closed() or self._on_site(page):
                return
            await page.goto(self.url, wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:
            logger.warning("Không mở được %s trên 1 tab: %s", self.url, exc)

    async def start(self) -> None:
        """Mở trình duyệt (nếu chưa có) và đảm bảo đủ N tab đang đứng sẵn ở trang nhập code."""
        async with self._lock:
            browser = await self.host.get()
            if self._context is None or self._browser is not browser:
                self._browser = browser
                self._context = await browser.new_context(viewport={"width": 1280, "height": 900}, locale="vi-VN")
                self._pages = []

            self._pages = [p for p in self._pages if not p.is_closed()]
            while len(self._pages) < self.num_tabs:
                pg = await self._context.new_page()
                self._hook(pg)
                self._pages.append(pg)
            await asyncio.gather(*[self._goto_site(p) for p in self._pages])
            logger.info("[%s] Đã mở sẵn %d tab tới %s", self.kind, len(self._pages), self.url)
            if self.kind == "v79":
                asyncio.ensure_future(self._verify_all("vừa mở tab"))
            if self.kind == "v79" and V79_REFRESH_SEC > 0 and (self._refresh_task is None or self._refresh_task.done()):
                self._refresh_task = asyncio.create_task(self._refresh_loop())

    def _hook(self, page: Page) -> None:
        """Bắt hộp thoại alert()/confirm() của trang (Playwright mặc định tự đóng và làm mất nội dung)."""

        async def on_dialog(d) -> None:
            self._dialogs[id(page)] = d.message or ""
            try:
                await d.accept()
            except Exception:
                pass

        page.on("dialog", lambda d: asyncio.ensure_future(on_dialog(d)))

        async def on_resp(r) -> None:
            # Lấy thẳng phản hồi API của trang (bỏ qua Cloudflare): đáng tin hơn việc dò popup trên giao diện
            try:
                req = r.request
                if req.resource_type not in ("fetch", "xhr"):
                    return
                host = urlparse(r.url).hostname or ""
                if "cloudflare" in host:
                    return
                low = r.url.lower()
                if req.method not in ("POST", "PUT") and not ("code" in low or "check" in low):
                    return
                self._resp[id(page)] = f"{r.status} {(await r.text())[:600]}"
            except Exception:
                pass

        page.on("response", lambda r: asyncio.ensure_future(on_resp(r)))

    @staticmethod
    def _api_message(raw: str) -> str:
        status, _, body = raw.partition(" ")

        def find(o):
            if isinstance(o, dict):
                for k in ("message", "msg", "error", "errorMessage", "detail", "description"):
                    v = o.get(k)
                    if isinstance(v, str) and v.strip():
                        return v.strip()
                for v in o.values():
                    r = find(v)
                    if r:
                        return r
            elif isinstance(o, list):
                for v in o:
                    r = find(v)
                    if r:
                        return r
            return None

        try:
            m = find(json.loads(body))
            if m:
                return m
        except Exception:
            pass
        return f"[API {status}] {body[:200]}"

    _V79_DBG_JS = r"""
    () => ({
      c: [...document.querySelectorAll('input')].filter(i => i.type !== 'hidden' && i.name !== 'cf-turnstile-response').map(i => i.value),
      tok: ((document.querySelector('[name="cf-turnstile-response"]') || {}).value || '').length,
      t: (document.body.innerText || '').replace(/\s+/g, ' ').slice(0, 300)
    })
    """

    _V79_LINES_JS = r"""() => (document.body.innerText || '').split('\n').map(s => s.trim()).filter(Boolean)"""

    _V79_READ_JS = r"""
    ([before, useDiff]) => {
      const vis = el => !!(el && (el.offsetParent || el.getClientRects().length));
      const sel = '.swal2-popup, [role=dialog], [role=alert], .modal.show, .ant-modal-content, .van-dialog, .toast-body, .Toastify__toast, .toast, .notification, .message, .msg, [class*=toast], [class*=popup], [class*=modal], [class*=notice]';
      const confirmBtns = [...document.querySelectorAll('button, [role=button], a, div, span')]
        .filter(e => vis(e) && /^xác nhận$/i.test((e.innerText || '').normalize('NFC').trim()));
      if (confirmBtns.length) {
        let n = confirmBtns[confirmBtns.length - 1];
        for (let i = 0; i < 8 && n.parentElement; i++) {
          n = n.parentElement;
          const lines = n.innerText.split('\n').map(s => s.trim()).filter(s => s && !/^(xác nhận|×|x)$/i.test(s));
          if (lines.length) return lines.join(' | ');
        }
      }
      const els = [...document.querySelectorAll(sel)].filter(vis);
      for (let i = els.length - 1; i >= 0; i--) {
        const t = els[i].innerText.split('\n').map(s => s.trim())
          .filter(s => s && !/^(ok|đóng|close|×|x)$/i.test(s)).join(' | ');
        if (t) return t;
      }
      if (useDiff) {
        const b = new Set(before);
        const KEY = /thành công|thất bại|không|sai|hết|đã|lỗi|invalid|success|fail|error|expired|chúc mừng|nhận|tài khoản|mã code/i;
        const l = (document.body.innerText || '').split('\n').map(s => s.trim())
          .filter(s => s && !b.has(s) && s.length < 300 && KEY.test(s));
        if (l.length) return l.join(' | ');
      }
      return null;
    }
    """

    _V79_CLOSE_JS = r"""
    () => {
      const vis = el => !!(el && (el.offsetParent || el.getClientRects().length));
      const cf = [...document.querySelectorAll('button, [role=button], a, div, span')]
        .filter(e => vis(e) && /^xác nhận$/i.test((e.innerText || '').normalize('NFC').trim()));
      const b = cf.length ? cf[cf.length - 1] : (document.querySelector('.swal2-confirm') ||
        [...document.querySelectorAll('[role=dialog] button, .modal.show button, .van-dialog button, .ant-modal-content button')]
          .filter(vis).find(x => /^(ok|đóng|close|xác nhận)$/i.test((x.innerText || '').trim())));
      if (b) b.click();
    }
    """

    async def _fill_v79(self, page: Page, code: str, account: str) -> None:
        async def fill(rx: str, idx: int, value: str) -> None:
            try:
                await page.get_by_placeholder(re.compile(rx, re.I)).first.fill(value, timeout=2500)
            except Exception:
                await page.locator("input[type=text], input:not([type])").nth(idx).fill(value, timeout=2500)

        await fill(r"code|mã", 0, code)
        await fill(r"tài khoản|tai khoan|account", 1, account)

    async def _click_v79(self, page: Page) -> bool:
        rx = re.compile(r"kiểm tra ngay", re.I)
        for loc in (page.get_by_role("button", name=rx), page.get_by_text(rx)):
            try:
                await loc.last.click(timeout=2500)
                return True
            except Exception:
                continue
        try:
            return bool(await page.evaluate(
                r"""() => { const c = [...document.querySelectorAll('button, [role=button], a, div, span')]
                  .filter(e => { const t = (e.innerText || '').normalize('NFC').trim(); return t.length < 30 && /kiểm tra ngay/i.test(t); });
                  const b = c[c.length - 1]; if (b) { b.click(); return true; } return false; }"""
            ))
        except Exception:
            return False

    async def _submit_v79(self, page: Page, code: str, account: str) -> str:
        """Nhập bằng thao tác thật của Playwright (gõ + bấm chuột), rồi chờ thông báo (popup / alert / chữ mới)."""
        pid = id(page)
        self._dialogs.pop(pid, None)
        await page.evaluate(self._V79_CLOSE_JS)
        await self._fill_v79(page, code, account)
        before = await page.evaluate(self._V79_LINES_JS)
        self._resp.pop(pid, None)
        if not await self._click_v79(page):
            return "Không tìm thấy nút KIỂM TRA NGAY"
        t0 = time.monotonic()
        resp: Optional[str] = None
        resp_t = 0.0
        while time.monotonic() - t0 < 15.0:
            now = time.monotonic()
            d = self._dialogs.pop(pid, None)
            if d:
                return d
            t = await page.evaluate(self._V79_READ_JS, [before, now - t0 > 1.5])
            if t:
                await page.evaluate(self._V79_CLOSE_JS)
                return str(t)
            r = self._resp.pop(pid, None)
            if r and resp is None:
                resp, resp_t = r, now
            if resp is not None and now - resp_t > 1.2:  # đã có phản hồi API mà popup không đọc được -> lấy chữ từ API
                await page.evaluate(self._V79_CLOSE_JS)
                return self._api_message(resp)
            await asyncio.sleep(0.05)
        try:  # không thấy gì: ghi lại giá trị 2 ô, token CF và chữ trên trang (chữ thôi, không chụp ảnh)
            i = await page.evaluate(self._V79_DBG_JS)
            self._dbg[pid] = f" | ô nhập: {i.get('c')} | token CF: {i.get('tok')} ký tự | chữ trên trang: {i.get('t')}"
        except Exception:
            pass
        return ""

    async def _reload_one(self, page: Page) -> None:
        try:
            if page.is_closed() or id(page) in self._busy:
                return
            await page.reload(wait_until="domcontentloaded", timeout=30000)
        except Exception:
            try:
                if not page.is_closed() and id(page) not in self._busy:
                    await page.goto(self.url, wait_until="domcontentloaded", timeout=30000)
            except Exception as exc:
                logger.warning("[%s] Không tải lại được 1 tab: %s", self.kind, exc)

    async def _refresh_loop(self) -> None:
        """Token Cloudflare hết hạn sau vài phút: cứ V79_REFRESH_SEC giây tải lại các tab đang rảnh để tự xác minh mới."""
        while True:
            await asyncio.sleep(V79_REFRESH_SEC)
            pages = [p for p in self._pages if not p.is_closed()]
            await asyncio.gather(*[self._reload_one(p) for p in pages], return_exceptions=True)
            logger.info("[%s] Đã tải lại %d tab để xác minh Cloudflare mới", self.kind, len(pages))
            await self._verify_all("tải lại định kỳ")

    async def get_ready_pages(self) -> List[Page]:
        # Trình duyệt đang chạy thì dùng luôn các tab hiện có (tab lạc trang sẽ tự về trang nhập code khi nhập),
        # không chờ mở lại từng tab làm chậm lần nhập đầu.
        if self._browser and self._browser.is_connected():
            live = [p for p in self._pages if not p.is_closed()]
            if live:
                return live
        await self.start()
        return [p for p in self._pages if not p.is_closed()]

    # ---- Cloudflare Turnstile ("Đang xác minh...") của trang V79 ----
    async def _click_turnstile(self, page: Page) -> None:
        """Bấm chuột thật vào ô vuông trong khung Cloudflare (ô nằm bên trái khung)."""
        try:
            el = await page.query_selector('iframe[src*="challenges.cloudflare.com"]')
            if not el:
                return
            await el.scroll_into_view_if_needed(timeout=1500)
            bb = await el.bounding_box()
            if bb and bb["width"] > 20:
                await page.mouse.click(bb["x"] + min(30.0, bb["width"] / 4), bb["y"] + bb["height"] / 2)
                return
        except Exception:
            pass
        try:
            await page.frame_locator('iframe[src*="challenges.cloudflare.com"]').locator("input[type=checkbox], label, body").first.click(timeout=800)
        except Exception:
            pass

    async def _verify_all(self, reason: str) -> None:
        """Cho từng tab tự xác minh (bấm ô nếu cần) rồi báo admin tab nào đã xác minh thành công."""
        pages = [p for p in self._pages if not p.is_closed()]

        async def one(i: int, p: Page):
            if id(p) in self._busy:
                return i, None
            return i, await self._wait_turnstile(p, timeout=40.0)

        res = await asyncio.gather(*[one(i + 1, p) for i, p in enumerate(pages)], return_exceptions=True)
        lines = []
        for r in res:
            if isinstance(r, Exception):
                continue
            i, ok = r
            lines.append(f"Tab {i}: " + ("⏳ đang nhập code" if ok is None else "✅ đã xác minh thành công" if ok else "❌ chưa xác minh được"))
        if self.notify and lines:
            try:
                await self.notify(f"🔐 Cloudflare ({reason}):\n" + "\n".join(lines))
            except Exception:
                pass

    async def _wait_turnstile(self, page: Page, timeout: float = 20.0) -> bool:
        """Chờ Cloudflare xác minh xong (có token). Tab được mở sẵn nên thường đã xong từ trước."""
        t_start = time.monotonic()
        deadline = t_start + timeout
        last_click = 0.0
        while time.monotonic() < deadline:
            try:
                st = await page.evaluate(self._TS_TOKEN_JS)
            except Exception:
                return False
            if not st.get("has") or st.get("token"):
                return True
            try:  # ô Cloudflare hiện "Thành công!" cũng tính là đã xác minh
                ft = await page.frame_locator('iframe[src*="challenges.cloudflare.com"]').locator("body").inner_text(timeout=300)
                if re.search(r"thành công|success", ft or "", re.I):
                    return True
            except Exception:
                pass
            now = time.monotonic()
            if now - last_click > 4.0 and now - t_start > 3.0:  # tự xác minh không được -> bấm ô «Xác minh bạn là con người»
                last_click = now
                await self._click_turnstile(page)
            await asyncio.sleep(0.15)
        return False

    async def _reset_turnstile(self, page: Page) -> None:
        """Token Turnstile chỉ dùng được 1 lần: làm mới để tab tự xác minh lại cho lần nhập sau."""
        try:
            await page.evaluate("() => { try { if (window.turnstile) window.turnstile.reset(); } catch (e) {} }")
        except Exception:
            pass

    async def submit_fast(self, page: Page, code: str, account: str) -> Tuple[str, str]:
        """Trả về (trạng_thái, nội_dung_thông_báo). Trạng thái: success | fail | bad_account | error."""
        self._busy.add(id(page))
        try:
            if page.is_closed():
                return "error", "Tab đã bị đóng."
            if not self._on_site(page):
                await page.goto(self.url, wait_until="domcontentloaded", timeout=30000)
            verified = True
            if self.kind == "v79":
                # Chỉ nhập code khi Cloudflare báo "Thành công!". Chưa xong thì tải lại tab 1 lần để xác minh lại.
                verified = await self._wait_turnstile(page)
                if not verified:
                    try:
                        await page.reload(wait_until="domcontentloaded", timeout=30000)
                    except Exception:
                        await page.goto(self.url, wait_until="domcontentloaded", timeout=30000)
                    verified = await self._wait_turnstile(page, timeout=25.0)
                if not verified:
                    return "error", "Cloudflare chưa báo «Thành công» nên CHƯA nhập code (tab sẽ thử xác minh lại)."
            if self.kind == "v79":
                note = await self._submit_v79(page, code, account)
            else:
                note = await page.evaluate(self._js, [code, account])
            if self.kind == "v79":
                await self._reset_turnstile(page)
            if not note:
                extra = "" if verified else " (Cloudflare chưa xác minh xong)"
                return "error", "Không bắt được thông báo (hết thời gian chờ)." + extra + self._dbg.pop(id(page), "")
            return classify_result(note), note
        except Exception as exc:
            return "error", f"Lỗi thao tác trình duyệt: {exc}"
        finally:
            self._busy.discard(id(page))

    async def close(self) -> None:
        if self._refresh_task:
            self._refresh_task.cancel()
            self._refresh_task = None
        async with self._lock:
            if self._context:
                try:
                    await self._context.close()
                except Exception:
                    pass
            self._context = None
            self._browser = None
            self._pages = []


# ==============================================================================
# ĐIỀU PHỐI. Mỗi game có 1 đối tượng riêng (hàng đợi code, TK, tab riêng):
#   - đối tượng "8k" là đối tượng chính: giữ userbot Telethon, quét ảnh/video, và chuyển tin V79 sang đối tượng "v79".
# ==============================================================================
class AutomationCoordinator:
    def __init__(self, bot_app: Application, game: str = "8k", host: Optional[BrowserHost] = None):
        self.bot_app = bot_app
        self.game = game
        self.tag = f"[{GAMES[game]}] "
        self.host = host or BrowserHost(HEADLESS_BROWSER)
        url = V79_URL if game == "v79" else TARGET_URL
        tabs = NUM_TABS_V79 if game == "v79" else NUM_TABS
        self.web_pool = CodeWebPool(url, game, tabs, self.host)
        self.web_pool.notify = self.notify
        self.lanes: Dict[str, "AutomationCoordinator"] = {game: self}
        self.tele_client: Optional[TelegramClient] = None
        self.login_state: Dict[str, object] = {}
        self.code_q: asyncio.Queue = asyncio.Queue()
        self.queued_codes: Set[str] = set()
        self.session_running = False
        self.session_bad: Set[str] = set()                 # TK bị web báo lỗi trong đợt này (bỏ qua để khỏi lặp vô hạn)
        self.active_scans = 0
        self.fresh_pending = 0
        self.acc_total = 0                                 # số TK đang chờ nhập code (cache, làm mới mỗi lần quét)
        self.cancel_epoch = 0                              # tăng lên mỗi lần /huy để dừng các đợt quét/nhập đang chạy
        self.used_codes: Set[str] = set()
        self.listening = False
        self.group_entities: Dict[int, object] = {}       # peer_id -> entity của các nhóm đang theo dõi
        self.group_titles: Dict[int, str] = {}            # peer_id -> tên nhóm (để nhận ra nhóm V79)
        self.seen_msg_ids: Set[Tuple[int, int]] = set()   # (chat_id, msg_id) đã xử lý
        self._poll_task: Optional[asyncio.Task] = None
        self._bg_tasks: Set[asyncio.Task] = set()

    def spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def notify_admin(self, text: str) -> None:
        try:
            await self.bot_app.bot.send_message(chat_id=ADMIN_ID, text=text)
        except Exception as exc:
            logger.error("Không gửi được tin nhắn về admin: %s", exc)

    async def notify(self, text: str) -> None:
        """Gửi admin, có gắn nhãn game ([8KBET] / [V79])."""
        await self.notify_admin(self.tag + text)

    async def warm_up_tabs(self) -> None:
        try:
            await self.web_pool.start()
            await self.notify(f"🌐 Đã mở sẵn {self.web_pool.ready_count()} tab riêng biệt tới {self.web_pool.url}")
        except Exception as exc:
            logger.exception("Không mở được trình duyệt")
            await self.notify(
                f"❌ Không mở được trình duyệt/tab: {exc}\n"
                "Nếu chạy trên server không có màn hình, hãy đặt HEADLESS_BROWSER=true "
                "và cài trình duyệt: playwright install chromium"
            )

    # ---------------------------- Userbot Telethon ----------------------------
    async def start_userbot_if_ready(self) -> Tuple[bool, str]:
        if self.login_state.get("step") in ("wait_phone", "wait_otp", "wait_2fa"):
            return False, "Đang trong quá trình đăng nhập nick Telegram."

        cfg = await store.get_tele_config()
        if not cfg:
            return False, "Chưa cấu hình API Telegram (api_id / api_hash) trong DB."

        api_id, api_hash, session_str = cfg

        if (
            self.listening
            and self.tele_client
            and self.tele_client.is_connected()
            and await self.tele_client.is_user_authorized()
        ):
            return True, f"Userbot đang theo dõi {len(self.group_entities)} nhóm."

        if self.tele_client:
            try:
                await self.tele_client.disconnect()
            except Exception:
                pass
            self.tele_client = None
            self.listening = False

        client = TelegramClient(StringSession(session_str), api_id, api_hash)
        try:
            await client.connect()
        except AuthKeyDuplicatedError:
            await store.save_session_string("")
            try:
                await client.disconnect()
            except Exception:
                pass
            return False, (
                "Session Telegram bị dùng từ 2 IP cùng lúc nên đã bị huỷ. "
                "Cần đăng nhập lại (số điện thoại + OTP) và chỉ chạy bot ở 1 nơi."
            )

        if not await client.is_user_authorized():
            self.tele_client = client
            return False, "Cần đăng nhập số điện thoại + OTP cho nick Telegram."

        new_session = client.session.save()
        if new_session and new_session != session_str:
            await store.save_session_string(new_session)

        self.tele_client = client
        return await self.refresh_groups()

    async def _resolve_group(self, client: TelegramClient, link: str):
        """Lấy entity của nhóm từ link t.me/..., @username hoặc link mời t.me/+xxxx."""
        m = re.search(r"(?:t\.me|telegram\.me)/(?:joinchat/|\+)([A-Za-z0-9_-]+)", link)
        if m:
            h = m.group(1)
            try:
                upd = await client(ImportChatInviteRequest(h))
                return upd.chats[0]
            except UserAlreadyParticipantError:
                info = await client(CheckChatInviteRequest(h))
                return info.chat
        entity = await client.get_entity(link)
        try:
            await client(JoinChannelRequest(entity))  # đã ở trong nhóm thì không có tác dụng
        except Exception as exc:
            logger.info("Bỏ qua bước tham gia nhóm %s: %s", link, exc)
        return entity

    async def refresh_groups(self) -> Tuple[bool, str]:
        """Đọc danh sách nhóm từ DB và (gắn lại) bộ theo dõi. Gọi lại mỗi khi thêm/sửa/xóa nhóm."""
        client = self.tele_client
        if not client or not client.is_connected() or not await client.is_user_authorized():
            return False, "Nick Telegram chưa đăng nhập, nhóm sẽ được theo dõi sau khi đăng nhập."

        client.remove_event_handler(self._on_new_group_message)
        groups = await store.list_groups()
        if not groups:
            self.group_entities = {}
            self.group_titles = {}
            self.listening = False
            return False, "Chưa có nhóm theo dõi nào. Bấm «👥 Nhóm theo dõi» để thêm."

        entities: Dict[int, object] = {}
        titles: Dict[int, str] = {}
        lines: List[str] = []
        for _gid, link in groups:
            try:
                ent = await self._resolve_group(client, link)
            except Exception as exc:
                logger.exception("Không tìm thấy nhóm %s", link)
                lines.append(f"❌ {link}: {exc}")
                continue
            pid = utils.get_peer_id(ent)
            entities[pid] = ent
            titles[pid] = str(getattr(ent, "title", "") or "")
            lines.append(f"✅ {getattr(ent, 'title', None) or link}")

        self.group_entities = entities
        self.group_titles = titles
        if not entities:
            self.listening = False
            return False, "Không gắn được nhóm nào:\n" + "\n".join(lines)

        client.add_event_handler(self._on_new_group_message, events.NewMessage(chats=list(entities.values())))

        # Ghi nhận tin cũ để không quét lại
        for pid, ent in entities.items():
            try:
                for m in await client.get_messages(ent, limit=10):
                    self._claim(m, pid)
            except Exception as exc:
                logger.warning("Không đọc được tin cũ của nhóm: %s", exc)
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll_group_loop())

        self.listening = True
        return True, "Đang theo dõi:\n" + "\n".join(lines)

    async def _poll_group_loop(self) -> None:
        """Cứ 3 giây hỏi lại các nhóm xem có tin mới chưa; bổ sung cho bộ nghe sự kiện."""
        while True:
            await asyncio.sleep(3)
            client = self.tele_client
            if not client or not client.is_connected():
                continue
            for pid, ent in list(self.group_entities.items()):
                try:
                    msgs = await client.get_messages(ent, limit=8)
                except Exception as exc:
                    logger.warning("Dò tin nhóm lỗi: %s", exc)
                    continue
                for m in sorted(msgs, key=lambda x: x.id):
                    if self._claim(m, pid):  # đánh dấu ngay để không quét lại
                        logger.info("Dò dự phòng thấy tin mới id=%s", m.id)
                        self.spawn(self._safe_process(m))

    async def _safe_process(self, msg) -> None:
        try:
            await self._process_message(msg)
        except Exception as exc:
            logger.exception("Lỗi xử lý tin nhắn nhóm")
            await self.notify_admin(f"❌ Lỗi khi xử lý tin nhắn mới trong nhóm: {exc}")

    def _detect_media_kind(self, msg) -> Optional[str]:
        if getattr(msg, "photo", None):
            return "image"
        if getattr(msg, "video", None) or getattr(msg, "gif", None):
            return "video"
        doc = getattr(msg, "document", None)
        if doc:
            mime = (getattr(doc, "mime_type", "") or "").lower()
            if mime.startswith("image/"):
                return "image"
            if mime.startswith("video/"):
                return "video"
        return None

    def _claim(self, msg, pid: Optional[int] = None) -> bool:
        """Đánh dấu tin đã nhận xử lý. Trả False nếu tin này đã được xử lý/đang xử lý (tránh quét lặp)."""
        keys = {(getattr(msg, "chat_id", None), msg.id)}
        if pid is not None:
            keys.add((pid, msg.id))
        if any(k in self.seen_msg_ids for k in keys):
            return False
        self.seen_msg_ids.update(keys)
        return True

    async def _on_new_group_message(self, event: events.NewMessage.Event) -> None:
        if not self._claim(event.message):
            return
        await self._safe_process(event.message)

    async def _process_message(self, msg) -> None:
        if not msg:
            return
        start_ts = time.monotonic()
        kind = self._detect_media_kind(msg)
        text = (getattr(msg, "raw_text", "") or "").strip()

        # Tin có chữ "V79" (trong nội dung hoặc tên nhóm) -> game V79: code 6 ký tự nằm trong chữ ẩn
        title = self.group_titles.get(getattr(msg, "chat_id", None), "") or str(
            getattr(getattr(msg, "chat", None), "title", "") or ""
        )
        if is_v79_text(text, title):
            await self.handle_v79(msg, text, start_ts)
            return

        text_codes = parse_text_codes(text.splitlines()) if text else []
        logger.info("Tin mới trong nhóm: id=%s media=%s code_trong_chu=%d", msg.id, kind, len(text_codes))

        if not kind and not text_codes:
            return

        if text_codes:
            await self.announce_and_add(text_codes, "tin nhắn chữ", start_ts)
        if not kind:
            return

        label_vi = "hình ảnh" if kind == "image" else "video"

        if kind == "image":
            data = await msg.download_media(file=bytes)  # tải thẳng vào RAM, ảnh nhỏ nên không đáng kể
            logger.info("Tải ảnh xong sau %.2fs", time.monotonic() - start_ts)
            if not data:
                self.spawn(self.notify("⚠️ Không tải được hình ảnh từ nhóm Telegram."))
                return
            await self.scan_image_bytes(data, start_ts)
        else:
            await self.scan_video_stream(msg, start_ts)

    # ------------------------------ V79 ------------------------------
    async def handle_v79(self, msg, text: str, start_ts: float) -> None:
        lane = self.lanes.get("v79")
        if lane is None:
            return
        codes = parse_v79_codes(v79_spoiler_parts(msg), text)
        logger.info("Tin V79: id=%s, %d code", msg.id, len(codes))
        if not codes:
            if self._detect_media_kind(msg) is None:
                lane.spawn(lane.notify("⚠️ Tin có chữ V79 nhưng không thấy code 6 ký tự nào."))
            return
        await lane.feed_text_codes(codes, start_ts)

    async def feed_text_codes(self, codes: List[str], start_ts: float) -> None:
        """Nhận code đã đọc sẵn từ chữ (V79): đẩy thẳng vào hàng đợi nhập."""
        await self.refresh_need()
        elapsed = time.monotonic() - start_ts
        if self.acc_total <= 0:
            self.spawn(self.notify("⚠️ Thấy code nhưng chưa có TK nào chờ nhập: " + ", ".join(codes)))
            return
        fresh = [c for c in codes if c not in self.used_codes and c not in self.queued_codes]
        if not fresh:
            return
        self.spawn(self.notify(f"🔍 Thấy {len(fresh)} code ({elapsed:.1f}s): " + ", ".join(fresh)))
        await self.add_codes(fresh)

    # ------------------------------ Quét ảnh / video (8KBET) ------------------------------
    async def refresh_need(self) -> int:
        """Đọc số TK đang chờ. Có bao nhiêu TK thì chỉ cần quét bấy nhiêu code."""
        try:
            self.acc_total = len(await store.load_accounts(self.game))
        except Exception:
            logger.exception("Không đọc được số TK chờ")
        return self.codes_needed()

    def _drop_queue(self) -> int:
        while True:
            try:
                self.code_q.get_nowait()
            except asyncio.QueueEmpty:
                break
        n = len(self.queued_codes)
        self.queued_codes.clear()
        self.fresh_pending = 0
        return n

    def cancel_pending(self) -> int:
        """Hủy đợt hiện tại: dừng quét, bỏ hết code đang chờ nhập. Trả về số code đã bỏ. TK giữ nguyên."""
        self.cancel_epoch += 1
        return self._drop_queue()

    def codes_needed(self) -> int:
        """Số code còn cần = số TK chờ - số code đã nằm trong hàng đợi/đang nhập."""
        return max(0, self.acc_total - len(self.queued_codes))

    async def scan_image_array(
        self,
        img: np.ndarray,
        start_ts: float,
        known: Set[str],
        fallback: bool = True,
        ep: Optional[int] = None,
    ) -> List[str]:
        """
        Dò nhanh vị trí các dòng chữ, rồi chỉ đọc kỹ (độ nét cao, đã xóa gạch ngang) đúng số dòng cần
        = số TK đang chờ. Đủ code là dừng. Ảnh không ra code mới dò lại ở cỡ lớn hơn; khung video thì không.
        """
        loop = asyncio.get_running_loop()
        if ep is None:
            ep = self.cancel_epoch
        new: List[str] = []

        def stop() -> bool:
            return self.cancel_epoch != ep or self.codes_needed() <= 0

        async def take(codes: List[str]) -> None:
            fresh = [c for c in codes if c not in known][: self.codes_needed()]
            if not fresh or self.cancel_epoch != ep:
                return
            known.update(fresh)
            new.extend(fresh)
            logger.info("Code %s sau %.2fs", fresh, time.monotonic() - start_ts)
            await self.add_codes(fresh)

        sides = [DET_SIDE]
        if fallback and max(img.shape[:2]) > DET_SIDE:
            sides.append(min(1280, max(img.shape[:2])))

        saw_candidates = False
        for side in sides:
            if stop():
                break
            t0 = time.monotonic()
            up, items = await loop.run_in_executor(_ocr_pool, detect_lines, img, side)
            logger.info(
                "Dò chữ cỡ %dpx: %d dòng ứng viên (%.2fs, tổng %.2fs)",
                side, len(items), time.monotonic() - t0, time.monotonic() - start_ts,
            )
            saw_candidates = saw_candidates or bool(items)
            step = max(self.codes_needed(), OCR_WORKERS)
            for i in range(0, len(items), step):
                if stop():
                    break
                futs = [
                    loop.run_in_executor(_ocr_pool, verify_line, up, box, txt) for box, txt in items[i : i + step]
                ]
                try:
                    for fut in asyncio.as_completed(futs):
                        try:
                            codes = await fut
                        except Exception:
                            logger.exception("Lỗi đọc 1 dòng")
                            continue
                        await take(codes)
                        if stop():
                            break
                finally:
                    for f in futs:
                        f.cancel()
            if new:
                break

        if not new and fallback and saw_candidates and not stop():
            try:
                codes = await loop.run_in_executor(_ocr_pool, ocr_fallback, img)
            except Exception:
                logger.exception("Lỗi quét dự phòng")
                codes = []
            await take(codes)
        return new

    async def _report_scan(
        self, label_vi: str, known: Set[str], start_ts: float, ep: Optional[int] = None
    ) -> None:
        if ep is not None and self.cancel_epoch != ep:
            return  # đã bị /huy, không báo nữa
        elapsed = time.monotonic() - start_ts
        if known:
            self.spawn(self.notify(f"🔍 Quét được {len(known)} code ({elapsed:.1f}s): " + ", ".join(sorted(known))))
        elif self.acc_total <= 0:
            self.spawn(self.notify("⚠️ Chưa có TK nào chờ nhập code nên bot không quét."))
        else:
            self.spawn(self.notify(f"❌ Không thấy code hợp lệ ({elapsed:.1f}s)"))

    async def scan_image_bytes(self, data: bytes, start_ts: float) -> None:
        self.active_scans += 1
        ep = self.cancel_epoch
        try:
            await self.refresh_need()
            self._ensure_session()
            img = await asyncio.to_thread(decode_image, data)
            if img is None:
                self.spawn(self.notify("⚠️ Không đọc được file ảnh."))
                return
            known: Set[str] = set()
            await self.scan_image_array(img, start_ts, known, ep=ep)
            await self._report_scan("hình ảnh", known, start_ts, ep)
        finally:
            self.active_scans -= 1

    async def scan_video_stream(self, msg, start_ts: float) -> None:
        """
        Video trong nhóm: tải dần từng đoạn 512KB xuống 1 file tạm trên đĩa (RAM không giữ video),
        cứ có thêm dữ liệu là chụp khung hình mới và quét code luôn. Đã có code và nhiều khung liền
        không ra code mới thì dừng tải sớm. Video không mở được khi đang tải dở (metadata nằm cuối file)
        thì tự chờ tải xong rồi mới quét.
        """
        client = self.tele_client
        if not client:
            return
        self.active_scans += 1
        ep = self.cancel_epoch
        known: Set[str] = set()
        try:
            await self.refresh_need()
            self._ensure_session()
            with tempfile.TemporaryDirectory() as tmpdir:
                path = os.path.join(tmpdir, "video.mp4")
                done = asyncio.Event()

                async def downloader() -> None:
                    try:
                        with open(path, "wb") as f:
                            async for chunk in client.iter_download(msg.media, request_size=VIDEO_CHUNK):
                                f.write(chunk)
                                f.flush()
                    finally:
                        done.set()

                dl = asyncio.create_task(downloader())
                state: dict = {}
                last_size = 0
                idle = 0
                try:
                    while True:
                        if self.cancel_epoch != ep:
                            break
                        finished = done.is_set()
                        size = os.path.getsize(path) if os.path.exists(path) else 0
                        if finished or size - last_size >= VIDEO_MIN_GROW:
                            last_size = size
                            frames = await asyncio.to_thread(grab_new_frames, path, state, finished)
                            for fr in frames:
                                if self.codes_needed() <= 0 or self.cancel_epoch != ep:
                                    break
                                new = await self.scan_image_array(fr, start_ts, known, fallback=False, ep=ep)
                                idle = 0 if new else idle + 1
                            if frames:
                                logger.info(
                                    "Video: đã %d KB, %d khung mới, %d code, %.2fs",
                                    size // 1024, len(frames), len(known), time.monotonic() - start_ts,
                                )
                            if known and self.codes_needed() <= 0 and not finished:
                                logger.info("Video: đủ code cho số TK đang chờ, dừng tải")
                                break
                            if known and idle >= VIDEO_IDLE_FRAMES and not finished:
                                logger.info("Video: dừng tải sớm vì không ra code mới")
                                break
                        if finished:
                            break
                        await asyncio.sleep(0.3)
                finally:
                    if not dl.done():
                        dl.cancel()
                    try:
                        await dl
                    except asyncio.CancelledError:
                        pass
                    except Exception as exc:
                        logger.warning("Tải video lỗi: %s", exc)
            await self._report_scan("video", known, start_ts, ep)
        except Exception:
            logger.exception("Lỗi quét video")
            self.spawn(self.notify("⚠️ Lỗi khi quét video."))
        finally:
            self.active_scans -= 1

    async def scan_video_file(self, media_path: str, start_ts: float) -> None:
        """Video admin gửi thẳng cho bot (đã có đủ file trên đĩa)."""
        self.active_scans += 1
        ep = self.cancel_epoch
        try:
            await self.refresh_need()
            self._ensure_session()
            known: Set[str] = set()
            frames = await asyncio.to_thread(grab_new_frames, media_path, {}, True)
            for fr in frames:
                if self.codes_needed() <= 0 or self.cancel_epoch != ep:
                    break
                await self.scan_image_array(fr, start_ts, known, fallback=False, ep=ep)
            await self._report_scan("video", known, start_ts, ep)
        finally:
            self.active_scans -= 1

    async def scan_file_and_redeem(
        self, media_path: str, kind: str, extra_codes: List[str], start_ts: float
    ) -> None:
        """Dùng cho ảnh/video admin gửi thẳng cho bot."""
        if extra_codes:
            await self.announce_and_add(extra_codes, "tin nhắn chữ", start_ts)
        if kind == "image":
            data = await asyncio.to_thread(lambda: open(media_path, "rb").read())
            await self.scan_image_bytes(data, start_ts)
        else:
            await self.scan_video_file(media_path, start_ts)

    async def announce_and_add(
        self, codes: List[str], label_vi: str, start_ts: float, extra: bool = False
    ) -> None:
        elapsed = time.monotonic() - start_ts
        self.spawn(self.notify(f"🔍 Quét được {len(codes)} code ({elapsed:.1f}s): " + ", ".join(codes)))
        await self.add_codes(codes)

    # ------------------------------ Nhập code -------------------------------
    async def add_codes(self, codes: List[str]) -> None:
        fresh = 0
        for c in codes:
            if c in self.used_codes or c in self.queued_codes:
                continue
            self.queued_codes.add(c)
            self.code_q.put_nowait((c, 0))
            fresh += 1
        if not fresh:
            return
        self.fresh_pending += fresh
        self._ensure_session()

    def _ensure_session(self) -> None:
        if not self.session_running:
            self.session_running = True
            self.spawn(self._run_session())

    async def _run_session(self) -> None:
        self.session_bad.clear()
        try:
            while True:
                ran = await self._redeem_round()
                if not ran:
                    break
                if self.code_q.empty():
                    break
        except Exception as exc:
            logger.exception("Lỗi đợt nhập code")
            self.spawn(self.notify(f"❌ Lỗi khi nhập code: {exc}"))
        finally:
            self.session_running = False

    async def _redeem_round(self) -> bool:
        accounts = [a for a in await store.load_accounts(self.game) if a not in self.session_bad]
        if not accounts:
            if self.queued_codes:
                self.spawn(self.notify("⚠️ Hết TK chờ nhập code. Code đang giữ: " + ", ".join(sorted(self.queued_codes))))
                if self.game == "v79":  # V79 có thừa code là bình thường, bỏ đi cho sạch hàng đợi
                    self._drop_queue()
            return False

        try:
            pages = await self.web_pool.get_ready_pages()
        except Exception as exc:
            self.spawn(self.notify(f"❌ Không dùng được trình duyệt/tab: {exc}"))
            return False
        if not pages:
            self.spawn(self.notify("❌ Không có tab nào sẵn sàng."))
            return False

        acc_q: asyncio.Queue = asyncio.Queue()
        for a in accounts:
            acc_q.put_nowait(a)

        stats: Dict[str, list] = {"success": [], "fail": [], "bad_account": [], "error": []}
        n_workers = min(len(pages), len(accounts))

        await asyncio.gather(
            *[self._tab_worker(i + 1, pages[i], acc_q, stats) for i in range(n_workers)],
            return_exceptions=True,
        )
        return True

    async def _next_code(self) -> Optional[Tuple[str, int]]:
        while True:
            try:
                return self.code_q.get_nowait()
            except asyncio.QueueEmpty:
                if self.active_scans <= 0:
                    return None
                await asyncio.sleep(0.01)

    async def _tab_worker(
        self,
        tab_no: int,
        page: Page,
        acc_q: "asyncio.Queue",
        stats: Dict[str, list],
    ) -> None:
        while True:
            try:
                account = acc_q.get_nowait()
            except asyncio.QueueEmpty:
                return

            item = await self._next_code()
            if item is None:
                return
            orig, attempt = item
            code = orig
            ep = self.cancel_epoch

            status, note = await self.web_pool.submit_fast(page, code, account)

            # 8KBET: web báo "Mã CODE sai" -> nhiều khả năng OCR nhầm ký tự giống nhau, thử các cách sửa
            # (V79 đọc thẳng từ chữ nên không cần)
            if self.game == "8k" and status == "fail" and VARIANT_TRIES > 0 and is_wrong_code(note):
                for v in code_variants(orig, VARIANT_TRIES):
                    if self.cancel_epoch != ep:
                        break
                    s2, n2 = await self.web_pool.submit_fast(page, v, account)
                    if s2 != "fail" or not is_wrong_code(n2):
                        status, note, code = s2, n2, v
                        break

            self.spawn(store.insert_scan_log(account, code, f"[{self.game}][{status}] {note}"))

            icon = {"success": "✅", "fail": "❌", "bad_account": "🚫"}.get(status, "⚠️")
            label = {"success": "THÀNH CÔNG", "fail": "THẤT BẠI", "bad_account": "LỖI TÀI KHOẢN"}.get(status, "CHƯA RÕ / LỖI")
            fix = f"\n↪ OCR đọc {orig}, đã tự sửa ký tự nhầm" if code != orig else ""
            self.spawn(self.notify(f"{icon} {label}\n👤 Tài khoản: {account}\n🎟️ Mã code: {code}\n📝 Ghi chú: {note}{fix}"))

            if status == "success":
                self.used_codes.update((orig, code))
                self.queued_codes.discard(orig)
                self.acc_total = max(0, self.acc_total - 1)
                stats["success"].append((account, code))
                self.spawn(store.remove_account(account, self.game))

            elif status == "fail":
                self.used_codes.update((orig, code))
                self.queued_codes.discard(orig)
                stats["fail"].append((account, code, note))

            elif status == "bad_account":
                self.session_bad.add(account)  # TK này lỗi: bỏ qua trong đợt này, khỏi lặp vô hạn
                if orig in self.queued_codes:  # chưa bị /huy thì chuyển code cho TK khác, TK giữ lại
                    self.code_q.put_nowait((orig, attempt))
                stats["bad_account"].append(account)

            else:
                stats["error"].append((account, code, note))
                if attempt < 1 and orig in self.queued_codes:
                    self.code_q.put_nowait((orig, attempt + 1))
                else:
                    self.used_codes.add(orig)
                    self.queued_codes.discard(orig)
                try:
                    await page.goto(self.web_pool.url, wait_until="domcontentloaded", timeout=30000)
                except Exception:
                    pass


# ==============================================================================
# GIAO DIỆN LỆNH & NÚT BẤM
# ==============================================================================
def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔐 Đăng ký / Đổi API & Nick Tele", callback_data="setup_tele"),
            ],
            [
                InlineKeyboardButton("➕ Thêm TK 8KBET", callback_data="reg_accounts:8k"),
                InlineKeyboardButton("➕ Thêm TK V79", callback_data="reg_accounts:v79"),
            ],
            [
                InlineKeyboardButton("📋 DS TK 8KBET", callback_data="list_accounts:8k"),
                InlineKeyboardButton("📋 DS TK V79", callback_data="list_accounts:v79"),
            ],
            [
                InlineKeyboardButton("🗑️ Xóa TK 8KBET", callback_data="clear_accounts:8k"),
                InlineKeyboardButton("🗑️ Xóa TK V79", callback_data="clear_accounts:v79"),
            ],
            [
                InlineKeyboardButton("👥 Nhóm theo dõi", callback_data="groups_menu"),
            ],
            [
                InlineKeyboardButton("📊 Trạng thái", callback_data="status"),
                InlineKeyboardButton("🛑 Hủy đợt nhập", callback_data="cancel_job"),
            ],
        ]
    )


async def groups_text_and_keyboard() -> Tuple[str, InlineKeyboardMarkup]:
    groups = await store.list_groups()
    rows: List[List[InlineKeyboardButton]] = []
    if groups:
        body = "\n".join(f"{i + 1}. {link}" for i, (_gid, link) in enumerate(groups))
        text = f"👥 Nhóm đang theo dõi ({len(groups)}):\n{body}\n\nBấm ✏️ để sửa link, 🗑️ để xóa."
        for gid, link in groups:
            short = re.sub(r"^https?://", "", link)[:26]
            rows.append(
                [
                    InlineKeyboardButton(f"✏️ {short}", callback_data=f"edit_group:{gid}"),
                    InlineKeyboardButton("🗑️ Xóa", callback_data=f"del_group:{gid}"),
                ]
            )
    else:
        text = "👥 Chưa có nhóm theo dõi nào."
    rows.append([InlineKeyboardButton("➕ Thêm nhóm", callback_data="add_group")])
    rows.append([InlineKeyboardButton("⬅️ Về menu chính", callback_data="back_menu")])
    return text, InlineKeyboardMarkup(rows)


def is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id == ADMIN_ID)


def _game_from(data: str) -> str:
    g = data.split(":", 1)[1] if ":" in data else "8k"
    return g if g in GAMES else "8k"


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    coord: AutomationCoordinator = context.bot_data["coord"]
    ok, status_msg = await coord.start_userbot_if_ready()
    groups = await store.list_groups()
    db_mode = "PostgreSQL" if store.use_pg else "SQLite Fallback"
    game_lines = []
    for g, lane in coord.lanes.items():
        n = len(await store.load_accounts(g))
        game_lines.append(f"• {GAMES[g]}: {n} TK chờ | tab {lane.web_pool.ready_count()}/{lane.web_pool.num_tabs} | {lane.web_pool.url}")
    text = (
        "🤖 BOT QUÉT CODE TỰ ĐỘNG (8KBET + V79)\n"
        f"• Lưu trữ dữ liệu: {db_mode}\n"
        f"• Số nhóm theo dõi: {len(groups)}\n"
        f"• Trạng thái Tele: {status_msg} ({'OK' if ok else 'Chưa xong'})\n"
        + "\n".join(game_lines)
        + "\n\nChọn chức năng bên dưới:"
    )
    await update.message.reply_text(text, reply_markup=main_menu_keyboard())


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    try:
        await query.answer()
    except Exception as exc:
        logger.warning("query.answer lỗi: %s", exc)

    user = update.effective_user
    if not user or user.id != ADMIN_ID:
        uid = user.id if user else None
        logger.warning("Từ chối callback từ user_id=%s (ADMIN_ID=%s)", uid, ADMIN_ID)
        if query.message:
            await query.message.reply_text(
                f"⛔ Tài khoản của bạn (ID: {uid}) chưa khớp ADMIN_ID ({ADMIN_ID})."
            )
        return

    coord: Optional[AutomationCoordinator] = context.bot_data.get("coord")
    if not coord:
        if query.message:
            await query.message.reply_text("⚠️ Bot chưa khởi tạo xong. Hãy gõ /start rồi bấm lại.")
        return

    data = query.data or ""
    try:
        if data == "setup_tele":
            coord.login_state["step"] = "wait_api_id"
            await query.message.reply_text(
                "Bước 1/3: Nhập api_id của nick Telegram (chỉ gồm chữ số, lấy tại my.telegram.org):"
            )

        elif data.startswith("reg_accounts"):
            game = _game_from(data)
            coord.login_state["step"] = "wait_accounts"
            coord.login_state["game"] = game
            existing_count = len(await store.load_accounts(game))
            await query.message.reply_text(
                f"[{GAMES[game]}] Hiện đang có {existing_count} tài khoản chờ nhập code.\n"
                "Gửi thêm danh sách tài khoản mới để nối tiếp vào danh sách "
                "(mỗi dòng 1 tài khoản, không làm mất các TK đang chờ):"
            )

        elif data.startswith("list_accounts"):
            game = _game_from(data)
            accs = await store.load_accounts(game)
            if not accs:
                await query.message.reply_text(f"[{GAMES[game]}] Chưa có tài khoản nào đang chờ nhập code.")
            else:
                body = "\n".join(f"{i + 1}. {a}" for i, a in enumerate(accs))
                await query.message.reply_text(f"📋 [{GAMES[game]}] TK chờ nhập code ({len(accs)}):\n{body}")

        elif data.startswith("clear_accounts"):
            game = _game_from(data)
            await store.clear_accounts(game)
            coord.lanes[game].acc_total = 0
            await query.message.reply_text(
                f"🗑️ Đã xóa toàn bộ TK chờ nhập code của {GAMES[game]}.",
                reply_markup=main_menu_keyboard(),
            )

        elif data == "status":
            await query.message.reply_text(await build_status_text(coord))

        elif data == "cancel_job":
            n = sum(lane.cancel_pending() for lane in coord.lanes.values())
            await query.message.reply_text(f"🛑 Đã hủy đợt hiện tại (cả 8KBET & V79): dừng quét, bỏ {n} code đang chờ. TK vẫn giữ nguyên.")

        elif data == "back_menu":
            await query.message.reply_text("Chọn chức năng bên dưới:", reply_markup=main_menu_keyboard())

        elif data == "groups_menu":
            text, kb = await groups_text_and_keyboard()
            await query.message.reply_text(text, reply_markup=kb)

        elif data == "add_group":
            coord.login_state["step"] = "wait_group_add"
            await query.message.reply_text(
                "Gửi link nhóm cần theo dõi (mỗi dòng 1 nhóm). Ví dụ:\n"
                "https://t.me/ten_nhom\n@ten_nhom\nhttps://t.me/+AbCdEfGh (link mời)"
            )

        elif data.startswith("edit_group:"):
            gid = int(data.split(":", 1)[1])
            current = dict(await store.list_groups()).get(gid)
            if not current:
                await query.message.reply_text("⚠️ Nhóm này không còn trong danh sách.")
                return
            coord.login_state["step"] = "wait_group_edit"
            coord.login_state["edit_id"] = gid
            await query.message.reply_text(f"Nhóm hiện tại: {current}\nGửi link mới để thay thế:")

        elif data.startswith("del_group:"):
            gid = int(data.split(":", 1)[1])
            await store.remove_group(gid)
            ok, msg = await coord.refresh_groups()
            text, kb = await groups_text_and_keyboard()
            await query.message.reply_text(f"🗑️ Đã xóa nhóm.\n{msg}\n\n{text}", reply_markup=kb)
    except Exception as exc:
        logger.exception("Lỗi xử lý callback data=%s", data)
        if query.message:
            await query.message.reply_text(f"❌ Lỗi khi xử lý nút bấm: {exc}")


async def on_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or not update.message or not update.message.text:
        return

    coord: AutomationCoordinator = context.bot_data["coord"]
    text = update.message.text.strip()
    step = coord.login_state.get("step")

    if step == "wait_group_add":
        links = [normalize_group_link(ln) for ln in text.splitlines() if ln.strip()]
        bad = [ln for ln, l in zip([x for x in text.splitlines() if x.strip()], links) if not l]
        links = [l for l in links if l]
        if not links:
            await update.message.reply_text("❌ Link không hợp lệ. Gửi lại dạng https://t.me/ten_nhom hoặc @ten_nhom:")
            return
        added = await store.add_groups(links)
        coord.login_state.pop("step", None)
        ok, msg = await coord.refresh_groups()
        note = f"\n⚠️ Bỏ qua dòng không hợp lệ: {', '.join(bad)}" if bad else ""
        added_str = "\n".join(f"• {x}" for x in added) if added else "(Không có nhóm mới — đã tồn tại)"
        gtext, kb = await groups_text_and_keyboard()
        await update.message.reply_text(
            f"✅ Đã thêm {len(added)} nhóm:\n{added_str}{note}\n\n{msg}\n\n{gtext}", reply_markup=kb
        )
        return

    if step == "wait_group_edit":
        link = normalize_group_link(text)
        if not link:
            await update.message.reply_text("❌ Link không hợp lệ. Gửi lại dạng https://t.me/ten_nhom hoặc @ten_nhom:")
            return
        gid = int(coord.login_state.get("edit_id", 0))
        if not await store.update_group(gid, link):
            await update.message.reply_text("⚠️ Link này đã có trong danh sách nhóm khác. Gửi link khác:")
            return
        coord.login_state.pop("step", None)
        coord.login_state.pop("edit_id", None)
        ok, msg = await coord.refresh_groups()
        gtext, kb = await groups_text_and_keyboard()
        await update.message.reply_text(f"✅ Đã đổi sang {link}\n{msg}\n\n{gtext}", reply_markup=kb)
        return

    if step == "wait_accounts":
        game = str(coord.login_state.get("game", "8k"))
        if game not in GAMES:
            game = "8k"
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        added, all_accs = await store.append_accounts(lines, game)
        coord.login_state.pop("step", None)
        coord.login_state.pop("game", None)
        coord.lanes[game].acc_total = len(all_accs)
        added_str = "\n".join(f"• {x}" for x in added) if added else "(Không có TK mới — tất cả đã tồn tại)"
        await update.message.reply_text(
            f"✅ [{GAMES[game]}] Đã thêm {len(added)} tài khoản mới (tổng đang chờ: {len(all_accs)} TK):\n{added_str}",
            reply_markup=main_menu_keyboard(),
        )
        return

    if step == "wait_api_id":
        if not text.isdigit():
            await update.message.reply_text("❌ api_id phải là chữ số. Vui lòng nhập lại:")
            return
        coord.login_state["api_id"] = int(text)
        coord.login_state["step"] = "wait_api_hash"
        await update.message.reply_text("Bước 2/3: Nhập api_hash của nick Telegram:")
        return

    if step == "wait_api_hash":
        api_id = int(coord.login_state["api_id"])
        api_hash = text
        await store.upsert_tele_api(api_id, api_hash)
        coord.login_state["api_hash"] = api_hash
        coord.login_state["step"] = "wait_phone"
        await update.message.reply_text(
            "Bước 3/3: Nhập số điện thoại nick Telegram kèm mã quốc gia (ví dụ: +84912345678):"
        )
        return

    if step == "wait_phone":
        api_id = int(coord.login_state["api_id"])
        api_hash = str(coord.login_state["api_hash"])
        phone = re.sub(r"\s+", "", text)

        try:
            if coord.tele_client:
                try:
                    await coord.tele_client.disconnect()
                except Exception:
                    pass
                coord.tele_client = None
                coord.listening = False
            client = TelegramClient(StringSession(), api_id, api_hash)
            await client.connect()
            sent = await client.send_code_request(phone)
        except Exception as exc:
            await update.message.reply_text(
                f"❌ Lỗi gửi OTP cho số {phone}: {exc}\nVui lòng kiểm tra lại api_id/api_hash/SĐT và nhập lại SĐT:"
            )
            return

        coord.tele_client = client
        coord.login_state["phone"] = phone
        coord.login_state["phone_code_hash"] = sent.phone_code_hash
        coord.login_state["step"] = "wait_otp"
        await update.message.reply_text("📩 Đã gửi mã OTP tới Telegram/SMS. Hãy nhập mã OTP (ví dụ 12345):")
        return

    if step == "wait_otp":
        otp = re.sub(r"\s+", "", text)
        client = coord.tele_client
        phone = str(coord.login_state.get("phone", ""))
        phone_code_hash = str(coord.login_state.get("phone_code_hash", ""))
        if not client:
            await update.message.reply_text("⚠️ Phiên đăng nhập hết hạn. Bấm /start để thử lại.")
            coord.login_state.clear()
            return
        try:
            await client.sign_in(phone=phone, code=otp, phone_code_hash=phone_code_hash)
        except SessionPasswordNeededError:
            coord.login_state["step"] = "wait_2fa"
            await update.message.reply_text(
                "🔒 Tài khoản bật xác minh 2 bước (2FA). Vui lòng nhập mật khẩu 2FA:"
            )
            return
        except Exception as exc:
            await update.message.reply_text(f"❌ Đăng nhập OTP thất bại: {exc}\nVui lòng nhập lại OTP:")
            return

        await _finish_login(update, coord, client)
        return

    if step == "wait_2fa":
        client = coord.tele_client
        if not client:
            await update.message.reply_text("⚠️ Phiên đăng nhập hết hạn. Bấm /start để thử lại.")
            coord.login_state.clear()
            return
        try:
            await client.sign_in(password=text)
        except Exception as exc:
            await update.message.reply_text(f"❌ Mật khẩu 2FA sai: {exc}\nVui lòng nhập lại:")
            return

        await _finish_login(update, coord, client)
        return


HELP_TEXT = (
    "📖 LỆNH ADMIN (game: 8k hoặc v79, bỏ trống = 8k)\n"
    "/menu – mở menu nút bấm\n"
    "/status – trạng thái bot\n"
    "/list [8k|v79] – danh sách TK đang chờ (bỏ trống = cả 2 game)\n"
    "/add [v79] tk1 tk2 … – thêm TK (cách nhau bằng dấu cách hoặc xuống dòng)\n"
    "/huy – HỦY ĐỢT đang chạy ở cả 2 game: dừng quét, bỏ code đang chờ (TK giữ nguyên)\n"
    "/huy v79 – chỉ hủy đợt của V79\n"
    "/huy [v79] tk1 tk2 – hủy TK khỏi danh sách chờ\n"
    "/huy [v79] all – hủy toàn bộ TK của game đó\n"
    "/xoa – như /huy\n"
    "/clear [8k|v79] – xóa toàn bộ TK (bỏ trống = cả 2 game)\n"
    "/codes – code đang chờ nhập\n"
    "/logs [n] – n lần nhập gần nhất (mặc định 10)\n"
    "/groups – nhóm đang theo dõi\n"
    "/addgroup link … – thêm nhóm theo dõi\n"
    "/delgroup số – xóa nhóm theo số thứ tự trong /groups\n"
    "/tabs – mở lại các tab trình duyệt\n"
    "/resetcode – cho phép nhập lại các code đã dùng\n"
    "/thoat – thoát thao tác đang nhập dở (đăng ký API, thêm nhóm…)\n\n"
    "Tin nhóm có chữ V79 → bot tự đọc code 6 ký tự trong chữ ẩn và nhập lên v79code.com.\n"
    "Tin còn lại → quét code 8K như cũ."
)


def admin_only(fn):
    @functools.wraps(fn)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not is_admin(update) or not update.message:
            return None
        return await fn(update, context)

    return wrapper


def _args_text(update: Update) -> str:
    parts = (update.message.text or "").split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


def _split_items(text: str) -> List[str]:
    return [x for x in re.split(r"[\s,;]+", text) if x]


def _split_game(text: str) -> Tuple[Optional[str], str]:
    """Tách chữ 8k/v79 ở đầu lệnh (nếu có). Trả về (game hoặc None, phần còn lại)."""
    parts = (text or "").split(None, 1)
    if parts and parts[0].lower() in GAMES:
        return parts[0].lower(), (parts[1].strip() if len(parts) > 1 else "")
    return None, (text or "").strip()


async def build_status_text(coord: AutomationCoordinator) -> str:
    groups = await store.list_groups()
    lines = [
        "📊 TRẠNG THÁI",
        f"• Lưu trữ: {'PostgreSQL' if store.use_pg else 'SQLite'}",
        f"• Nick Tele: {'đang theo dõi ' + str(len(coord.group_entities)) + '/' + str(len(groups)) + ' nhóm' if coord.listening else 'chưa chạy'}",
    ]
    for g, lane in coord.lanes.items():
        accs = await store.load_accounts(g)
        lines.append(
            f"— {GAMES[g]} —\n"
            f"  Tab: {lane.web_pool.ready_count()}/{lane.web_pool.num_tabs} | TK chờ: {len(accs)} | "
            f"Code chờ: {len(lane.queued_codes)}\n"
            f"  Đang quét: {lane.active_scans} | Đang nhập: {'có' if lane.session_running else 'không'}"
        )
    return "\n".join(lines)


@admin_only
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(HELP_TEXT)


@admin_only
async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("Chọn chức năng bên dưới:", reply_markup=main_menu_keyboard())


@admin_only
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(await build_status_text(context.bot_data["coord"]))


@admin_only
async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    game, _ = _split_game(_args_text(update))
    games = [game] if game else list(GAMES)
    parts: List[str] = []
    for g in games:
        accs = await store.load_accounts(g)
        if not accs:
            parts.append(f"[{GAMES[g]}] Chưa có TK nào đang chờ nhập code.")
        else:
            body = "\n".join(f"{i + 1}. {a}" for i, a in enumerate(accs))
            parts.append(f"📋 [{GAMES[g]}] TK chờ nhập code ({len(accs)}):\n{body}")
    await update.message.reply_text("\n\n".join(parts))


@admin_only
async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    game, rest = _split_game(_args_text(update))
    game = game or "8k"
    items = _split_items(rest)
    if not items:
        await update.message.reply_text("Dùng: /add tk1 tk2 tk3 (8KBET) hoặc /add v79 tk1 tk2 (V79)")
        return
    added, all_accs = await store.append_accounts(items, game)
    context.bot_data["coord"].lanes[game].acc_total = len(all_accs)
    added_str = ", ".join(added) if added else "(không có TK mới – đã tồn tại hết)"
    await update.message.reply_text(f"✅ [{GAMES[game]}] Thêm {len(added)} TK: {added_str}\nTổng đang chờ: {len(all_accs)}")


@admin_only
async def cmd_huy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/huy = hủy đợt đang chạy · /huy [v79] tk… = hủy TK khỏi danh sách chờ · /huy [v79] all = hủy hết TK."""
    coord: AutomationCoordinator = context.bot_data["coord"]
    game, rest = _split_game(_args_text(update))

    if not rest:
        games = [game] if game else list(GAMES)
        n = sum(coord.lanes[g].cancel_pending() for g in games)
        left = ", ".join(f"{GAMES[g]}: {len(await store.load_accounts(g))}" for g in games)
        await update.message.reply_text(
            f"🛑 Đã hủy đợt hiện tại: dừng quét, bỏ {n} code đang chờ nhập.\nTK vẫn giữ nguyên ({left})."
        )
        return

    g = game or "8k"
    lane = coord.lanes[g]
    if rest.lower() in ("all", "tatca", "tất cả"):
        lane.cancel_pending()
        await store.clear_accounts(g)
        lane.acc_total = 0
        await update.message.reply_text(f"🛑 Đã hủy đợt hiện tại và xóa toàn bộ TK chờ nhập code của {GAMES[g]}.")
        return

    existing = {a.casefold(): a for a in await store.load_accounts(g)}
    removed: List[str] = []
    missing: List[str] = []
    for name in _split_items(rest):
        real = existing.pop(name.casefold(), None)
        if real:
            await store.remove_account(real, g)
            removed.append(real)
        else:
            missing.append(name)
    lane.acc_total = max(0, lane.acc_total - len(removed))
    lines = []
    if removed:
        lines.append(f"🗑️ [{GAMES[g]}] Đã hủy TK: " + ", ".join(removed))
    if missing:
        lines.append("⚠️ Không có trong danh sách chờ: " + ", ".join(missing))
    lines.append(f"Còn {len(existing)} TK chờ nhập code ({GAMES[g]}).")
    await update.message.reply_text("\n".join(lines))


@admin_only
async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    coord: AutomationCoordinator = context.bot_data["coord"]
    game, _ = _split_game(_args_text(update))
    games = [game] if game else list(GAMES)
    for g in games:
        await store.clear_accounts(g)
        coord.lanes[g].acc_total = 0
    await update.message.reply_text("🗑️ Đã xóa toàn bộ TK chờ nhập code của: " + ", ".join(GAMES[g] for g in games))


@admin_only
async def cmd_codes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    coord: AutomationCoordinator = context.bot_data["coord"]
    parts = []
    for g, lane in coord.lanes.items():
        waiting = sorted(lane.queued_codes)
        parts.append(
            f"🎟️ [{GAMES[g]}] Code đang chờ nhập ({len(waiting)}): " + (", ".join(waiting) if waiting else "không có")
            + f"\nĐã dùng trong phiên này: {len(lane.used_codes)}"
        )
    await update.message.reply_text("\n\n".join(parts))


@admin_only
async def cmd_logs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    arg = _args_text(update)
    n = int(arg) if arg.isdigit() else 10
    rows = await store.recent_logs(n)
    if not rows:
        await update.message.reply_text("Chưa có lịch sử nhập code.")
        return
    await update.message.reply_text("🧾 Lịch sử gần nhất:\n" + "\n".join(f"• {a} ← {c}: {note}" for a, c, note in rows))


@admin_only
async def cmd_groups(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = await groups_text_and_keyboard()
    await update.message.reply_text(text, reply_markup=kb)


@admin_only
async def cmd_addgroup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    coord: AutomationCoordinator = context.bot_data["coord"]
    links = [normalize_group_link(x) for x in _split_items(_args_text(update))]
    links = [l for l in links if l]
    if not links:
        await update.message.reply_text("Dùng: /addgroup https://t.me/ten_nhom  (hoặc @ten_nhom, link mời t.me/+...)")
        return
    added = await store.add_groups(links)
    ok, msg = await coord.refresh_groups()
    await update.message.reply_text(f"✅ Đã thêm {len(added)} nhóm mới.\n{msg}")


@admin_only
async def cmd_delgroup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    coord: AutomationCoordinator = context.bot_data["coord"]
    arg = _args_text(update)
    groups = await store.list_groups()
    if not arg.isdigit() or not (1 <= int(arg) <= len(groups)):
        await update.message.reply_text("Dùng: /delgroup <số thứ tự>. Xem số trong /groups")
        return
    gid, link = groups[int(arg) - 1]
    await store.remove_group(gid)
    ok, msg = await coord.refresh_groups()
    await update.message.reply_text(f"🗑️ Đã xóa nhóm {link}\n{msg}")


@admin_only
async def cmd_tabs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    coord: AutomationCoordinator = context.bot_data["coord"]
    for lane in coord.lanes.values():
        coord.spawn(lane.web_pool.start())
    await update.message.reply_text("🌐 Đang mở lại các tab (8KBET + V79), xem kết quả bằng /status.")


@admin_only
async def cmd_resetcode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    coord: AutomationCoordinator = context.bot_data["coord"]
    n = 0
    for lane in coord.lanes.values():
        n += len(lane.used_codes)
        lane.used_codes.clear()
    await update.message.reply_text(f"♻️ Đã xóa {n} code đã dùng, các code này có thể nhập lại.")


@admin_only
async def cmd_thoat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    coord: AutomationCoordinator = context.bot_data["coord"]
    coord.login_state.clear()
    await update.message.reply_text("↩️ Đã thoát thao tác đang nhập dở.", reply_markup=main_menu_keyboard())


BOT_COMMANDS = [
    BotCommand("menu", "Mở menu"),
    BotCommand("status", "Trạng thái bot"),
    BotCommand("list", "Danh sách TK chờ: /list [v79]"),
    BotCommand("add", "Thêm TK: /add [v79] tk1 tk2"),
    BotCommand("huy", "Hủy đợt / hủy TK: /huy [v79] [tk|all]"),
    BotCommand("clear", "Xóa toàn bộ TK: /clear [v79]"),
    BotCommand("codes", "Code đang chờ nhập"),
    BotCommand("logs", "Lịch sử nhập code"),
    BotCommand("groups", "Nhóm theo dõi"),
    BotCommand("addgroup", "Thêm nhóm"),
    BotCommand("delgroup", "Xóa nhóm theo số"),
    BotCommand("tabs", "Mở lại tab"),
    BotCommand("resetcode", "Cho nhập lại code đã dùng"),
    BotCommand("thoat", "Thoát thao tác dở"),
    BotCommand("help", "Danh sách lệnh"),
]


async def on_admin_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin gửi ảnh/video thẳng cho bot để quét và nhập code 8KBET ngay (dùng để thử, không cần chờ nhóm)."""
    if not is_admin(update) or not update.message:
        return
    coord: Optional[AutomationCoordinator] = context.bot_data.get("coord")
    if not coord:
        return

    msg = update.message
    kind = None
    tg_file = None
    try:
        if msg.photo:
            kind, tg_file = "image", await msg.photo[-1].get_file()
        elif msg.video:
            kind, tg_file = "video", await msg.video.get_file()
        elif msg.document and (msg.document.mime_type or "").startswith("image/"):
            kind, tg_file = "image", await msg.document.get_file()
        elif msg.document and (msg.document.mime_type or "").startswith("video/"):
            kind, tg_file = "video", await msg.document.get_file()
    except Exception as exc:
        await msg.reply_text(f"❌ Không tải được file (video quá 20MB bot không tải được): {exc}")
        return
    if not kind or not tg_file:
        return

    await msg.reply_text("📥 Đã nhận file, đang quét code 8KBET...")
    start_ts = time.monotonic()
    with tempfile.TemporaryDirectory() as tmpdir:
        path = os.path.join(tmpdir, "media" + (".jpg" if kind == "image" else ".mp4"))
        await tg_file.download_to_drive(path)
        try:
            await coord.scan_file_and_redeem(path, kind, [], start_ts)
        except Exception as exc:
            logger.exception("Lỗi quét file admin gửi")
            await msg.reply_text(f"❌ Lỗi khi quét: {exc}")


async def _finish_login(update: Update, coord: AutomationCoordinator, client: TelegramClient) -> None:
    session_str = client.session.save()
    if session_str:
        await store.save_session_string(session_str)

    coord.login_state.clear()
    coord.tele_client = client
    ok, msg = await coord.refresh_groups()
    for lane in coord.lanes.values():
        coord.spawn(lane.web_pool.start())
    await update.message.reply_text(
        f"✅ Đăng nhập & lưu session thành công!\n{msg}",
        reply_markup=main_menu_keyboard(),
    )


async def post_init(app: Application) -> None:
    await store.init_db()
    host = BrowserHost(HEADLESS_BROWSER)
    coord = AutomationCoordinator(app, "8k", host)          # đối tượng chính: userbot + quét ảnh/video 8KBET
    v79 = AutomationCoordinator(app, "v79", host)           # đối tượng V79: tab + hàng đợi riêng
    coord.lanes = {"8k": coord, "v79": v79}
    v79.lanes = coord.lanes
    app.bot_data["coord"] = coord

    try:
        await app.bot.set_my_commands(BOT_COMMANDS)
    except Exception as exc:
        logger.warning("Không đặt được menu lệnh: %s", exc)

    coord.spawn(coord.warm_up_tabs())
    coord.spawn(v79.warm_up_tabs())
    coord.spawn(asyncio.to_thread(warm_up_ocr))

    try:
        ok, msg = await coord.start_userbot_if_ready()
    except Exception as exc:
        logger.exception("Lỗi khởi động userbot")
        ok, msg = False, f"Lỗi khởi động userbot: {exc}"
    await coord.notify_admin(f"🚀 Bot đã khởi động (8KBET + V79).\n• Trạng thái: {msg} (Ready={ok})")


async def post_shutdown(app: Application) -> None:
    coord: Optional[AutomationCoordinator] = app.bot_data.get("coord")
    if coord:
        for lane in coord.lanes.values():
            for t in list(lane._bg_tasks):
                t.cancel()
            try:
                await lane.web_pool.close()
            except Exception:
                pass
        try:
            await coord.host.close()
        except Exception:
            pass
        if coord.tele_client:
            try:
                await coord.tele_client.disconnect()
            except Exception:
                pass
    _ocr_pool.shutdown(wait=False)


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit(
            "Chưa đặt biến môi trường BOT_TOKEN. Hãy cấp token mới ở @BotFather rồi đặt BOT_TOKEN=<token>."
        )
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler(["huy", "xoa"], cmd_huy))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("codes", cmd_codes))
    app.add_handler(CommandHandler("logs", cmd_logs))
    app.add_handler(CommandHandler("groups", cmd_groups))
    app.add_handler(CommandHandler("addgroup", cmd_addgroup))
    app.add_handler(CommandHandler("delgroup", cmd_delgroup))
    app.add_handler(CommandHandler("tabs", cmd_tabs))
    app.add_handler(CommandHandler("resetcode", cmd_resetcode))
    app.add_handler(CommandHandler("thoat", cmd_thoat))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_message))
    app.add_handler(
        MessageHandler(
            filters.PHOTO | filters.VIDEO | filters.Document.IMAGE | filters.Document.VIDEO,
            on_admin_media,
        )
    )
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
