import asyncio
import logging
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Set, Tuple

import cv2
import numpy as np
import psycopg
from playwright.async_api import Browser, BrowserContext, Page, async_playwright
from rapidocr_onnxruntime import RapidOCR
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession
from telethon.tl.functions.channels import JoinChannelRequest

# ==============================================================================
# CẤU HÌNH (đặt qua biến môi trường, KHÔNG ghi token vào code)
# ==============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "9220244280"))
TARGET_GROUP = os.getenv("TARGET_GROUP", "https://t.me/vn8kbet")
TARGET_URL = os.getenv("TARGET_URL", "https://code8k8k.vip/")
NUM_TABS = int(os.getenv("NUM_TABS", "12"))
# Tự chuyển sang chế độ không giao diện (headless) khi chạy trên Linux không có màn hình (server).
# Muốn ép thủ công thì đặt HEADLESS_BROWSER=true hoặc false.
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

# Mẫu code của 8KBet: "8K" + 6 ký tự chữ/số (vd: 8KCFqsx5). OCR hay đọc nhầm 8K thành BK nên cho phép.
# Nếu sau này code đổi định dạng thì sửa dòng này.
CODE_REGEX = re.compile(r"[8B][Kk][A-Za-z0-9]{6}")

# Từ khóa nhận diện kết quả trên web (chữ thường). Sửa nếu web đổi câu thông báo.
SUCCESS_KEYWORDS = [
    "thành công", "thanh cong", "success", "chúc mừng", "nhận được", "đã được cộng",
]
FAIL_KEYWORDS = [
    "thất bại", "that bai", "không tồn tại", "khong ton tai", "hết hạn", "het han",
    "đã sử dụng", "da su dung", "đã được sử dụng", "không hợp lệ", "khong hop le",
    "sai code", "không đúng", "lỗi", "đã hết", "đã nhận rồi", "không đủ",
    "failed", "invalid", "expired", "error",
]
# Lỗi do TÀI KHOẢN (không đốt code, bỏ qua TK này trong đợt này, TK vẫn giữ trong danh sách chờ)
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
                            account_name TEXT UNIQUE NOT NULL,
                            sort_order INTEGER NOT NULL DEFAULT 0,
                            created_at TIMESTAMPTZ DEFAULT NOW()
                        );
                        """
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
                        account_name TEXT UNIQUE NOT NULL,
                        sort_order INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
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
                conn.commit()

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

    def _next_sort_order_sync(self) -> int:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 FROM code_accounts;")
                    return int(cur.fetchone()[0])
        with self._connect_sqlite() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM code_accounts"
            ).fetchone()
            return int(row["n"])

    def append_accounts_sync(self, new_accounts: List[str]) -> Tuple[List[str], List[str]]:
        """Thêm TK mới vào cuối danh sách, không xóa TK cũ."""
        existing = self.load_accounts_sync()
        existing_set = set(existing)
        added: List[str] = []

        for acc in new_accounts:
            item = acc.strip()
            if item and item not in existing_set:
                existing_set.add(item)
                added.append(item)

        if not added:
            return [], existing

        start_order = self._next_sort_order_sync()
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    for offset, acc in enumerate(added):
                        cur.execute(
                            """
                            INSERT INTO code_accounts (account_name, sort_order)
                            VALUES (%s, %s)
                            ON CONFLICT (account_name) DO NOTHING;
                            """,
                            (acc, start_order + offset),
                        )
        else:
            with self._connect_sqlite() as conn:
                for offset, acc in enumerate(added):
                    conn.execute(
                        "INSERT OR IGNORE INTO code_accounts (account_name, sort_order) VALUES (?, ?)",
                        (acc, start_order + offset),
                    )
                conn.commit()

        return added, self.load_accounts_sync()

    def remove_account_sync(self, account: str) -> None:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM code_accounts WHERE account_name = %s;", (account,))
        else:
            with self._connect_sqlite() as conn:
                conn.execute("DELETE FROM code_accounts WHERE account_name = ?", (account,))
                conn.commit()

    def clear_accounts_sync(self) -> None:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM code_accounts;")
        else:
            with self._connect_sqlite() as conn:
                conn.execute("DELETE FROM code_accounts")
                conn.commit()

    def load_accounts_sync(self) -> List[str]:
        if self.use_pg:
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT account_name FROM code_accounts ORDER BY sort_order ASC, id ASC;"
                    )
                    return [str(r[0]) for r in cur.fetchall()]
        with self._connect_sqlite() as conn:
            rows = conn.execute(
                "SELECT account_name FROM code_accounts ORDER BY sort_order ASC, id ASC"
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

    async def append_accounts(self, new_accounts: List[str]) -> Tuple[List[str], List[str]]:
        async with self._lock:
            return await asyncio.to_thread(self.append_accounts_sync, new_accounts)

    async def remove_account(self, account: str) -> None:
        async with self._lock:
            await asyncio.to_thread(self.remove_account_sync, account)

    async def clear_accounts(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self.clear_accounts_sync)

    async def load_accounts(self) -> List[str]:
        return await asyncio.to_thread(self.load_accounts_sync)

    async def insert_scan_log(self, account: str, code: str, note: str) -> None:
        async with self._lock:
            await asyncio.to_thread(self.insert_scan_log_sync, account, code, note)


store = PostgresStore(DATABASE_URL)


# ==============================================================================
# QUÉT HÌNH ẢNH & VIDEO, TRÍCH XUẤT CODE
# ==============================================================================
OCR_WORKERS = 4
_ocr_pool = ThreadPoolExecutor(OCR_WORKERS)
_tls = threading.local()


def _engine() -> RapidOCR:
    if not hasattr(_tls, "e"):
        _tls.e = RapidOCR()
    return _tls.e


IGNORE_WORDS = {
    "8KBET", "NHAPCODE", "KIEMTRACODE", "TAIKHOAN", "MACODE", "TRANGNHAPCODE",
    "THANG", "THATBAI", "THANHCONG", "CODE", "FREE", "VIP", "WIN", "THIENTUONG",
    "GIAITRI", "CHOBAN", "THEODOI", "THEM", "SIEULIXI", "NGAYVANG", "HANGTHANG",
}


def parse_candidate_codes(texts: List[str], allow_fallback: bool = True) -> List[str]:
    """
    Ưu tiên tìm đúng mẫu code 8K + 6 ký tự trong từng dòng OCR (đã bỏ khoảng trắng/dấu,
    nên vẫn bắt được khi OCR tách hoặc dính nhiều code trên một dòng).
    Nếu không có mẫu nào thì mới dùng cách lọc chung (chỉ khi allow_fallback).
    """
    found: List[str] = []
    seen: Set[str] = set()

    for line in texts:
        compact = re.sub(r"[^A-Za-z0-9]", "", line)
        for m in CODE_REGEX.finditer(compact):
            code = "8K" + m.group(0)[2:]
            if code not in seen:
                seen.add(code)
                found.append(code)

    if found or not allow_fallback:
        return found

    for line in texts:
        for tok in re.split(r"[\s,|;/\\:]+", line):
            cleaned = re.sub(r"[^A-Za-z0-9]", "", tok)
            if not (6 <= len(cleaned) <= 24):
                continue
            if cleaned.upper() in IGNORE_WORDS:
                continue
            if not (re.search(r"[A-Za-z]", cleaned) and re.search(r"\d", cleaned)):
                continue
            if cleaned not in seen:
                seen.add(cleaned)
                found.append(cleaned)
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


def _run_ocr(img: np.ndarray, out: List[str]) -> None:
    if img is None or img.size == 0:
        return
    result, _ = _engine()(img, use_cls=False)  # bỏ bước nhận diện góc xoay cho nhanh hơn
    if result:
        for item in result:
            if len(item) >= 2 and item[1]:
                txt = str(item[1]).strip()
                if txt:
                    out.append(txt)


def decode_image(data: bytes) -> Optional[np.ndarray]:
    if not data:
        return None
    return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)


def find_text_boxes(img: np.ndarray) -> List[Tuple[int, int, int, int]]:
    """Tìm từng dòng chữ vàng (mỗi dòng 1 code). Chỉnh dải màu nếu ảnh khác."""
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (18, 70, 150), (45, 255, 255))
    mask = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_RECT, (25, 5)))
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    W = img.shape[1]
    boxes: List[Tuple[int, int, int, int]] = []
    for c in cnts:
        x, y, w, h = cv2.boundingRect(c)
        if w >= W * 0.08 and h >= 10 and w / h >= 2.5:
            boxes.append((x, y, w, h))
    return sorted(boxes, key=lambda b: b[1])


def ocr_line(img: np.ndarray, box: Tuple[int, int, int, int]) -> str:
    x, y, w, h = box
    p = 6
    crop = img[max(0, y - p) : y + h + p, max(0, x - p) : x + w + p]
    if crop is None or crop.size == 0:
        return ""
    res, _ = _engine()(crop, use_det=False, use_cls=False, use_rec=True)
    if not res:
        return ""
    r = res[0]
    return str(r[0] if isinstance(r, (list, tuple)) else r)


# Quét ảnh theo từng lượt, lượt 1 nhanh nhất để bot nhập code ngay, các lượt sau chỉ bổ sung.
def ocr_pass_full(img: np.ndarray) -> List[str]:
    lines: List[str] = []
    _run_ocr(_upscale(img, min_long=960, max_factor=2.5), lines)
    return lines


def ocr_pass_band(img: np.ndarray, top: float, bottom: float) -> List[str]:
    """Quét 1 dải ngang của ảnh để code ở dải đầu ra sớm, không phải chờ đọc xong cả ảnh."""
    h = img.shape[0]
    band = img[int(h * top) : int(h * bottom), :]
    lines: List[str] = []
    if band.size:
        _run_ocr(_upscale(band, min_long=960, max_factor=2.5), lines)
    return lines


def ocr_pass_tiles(img: np.ndarray) -> List[str]:
    lines: List[str] = []
    w = img.shape[1]
    for reg in (img[:, : int(w * 0.36)], img[:, int(w * 0.64) :]):
        if reg.size:
            _run_ocr(_upscale(reg, min_long=1000, max_factor=3.0), lines)
    return lines


def ocr_pass_enhanced(img: np.ndarray) -> List[str]:
    lines: List[str] = []
    _run_ocr(_enhance(_upscale(img, min_long=1200, max_factor=3.0)), lines)
    return lines


def _ocr_frames(frames: List[np.ndarray]) -> Tuple[List[str], List[str]]:
    """Video: quét toàn khung hình trước; chỉ quét thêm 2 cột nếu chưa thấy code nào."""
    raw_lines: List[str] = []
    for frame in frames:
        if frame is not None and frame.size:
            raw_lines.extend(ocr_pass_full(frame))
    codes = parse_candidate_codes(raw_lines, allow_fallback=False)
    if not codes:
        for frame in frames:
            if frame is not None and frame.size:
                raw_lines.extend(ocr_pass_tiles(frame))
        codes = parse_candidate_codes(raw_lines, allow_fallback=False)
    return codes, raw_lines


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


def _read_video_frames(video_path: str, n: int = 6) -> List[np.ndarray]:
    frames: List[np.ndarray] = []
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return frames

    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    if total > 0:
        ratios = list(np.linspace(0.05, 0.99, n))
        indices = sorted(
            {min(total - 1, max(0, int(total * r))) for r in ratios} | {max(0, total - 2)}
        )
        for idx in indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            if ok and frame is not None:
                frames.append(frame)
    cap.release()

    if frames:
        return frames

    # Không seek được thì đọc tuần tự
    cap = cv2.VideoCapture(video_path)
    allf: List[np.ndarray] = []
    while len(allf) < 900:
        ok, frame = cap.read()
        if not ok or frame is None:
            break
        allf.append(frame)
    cap.release()
    if not allf:
        return []
    step = max(1, len(allf) // n)
    picked = allf[::step][:n]
    if allf[-1] is not picked[-1]:
        picked.append(allf[-1])
    return picked


def extract_codes_from_video(video_path: str) -> Tuple[List[str], List[str]]:
    frames = _read_video_frames(video_path)
    if not frames:
        return [], []

    # Bỏ các khung gần giống nhau để quét nhanh hơn
    unique: List[np.ndarray] = []
    last_small = None
    for f in frames:
        small = cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (64, 64))
        if last_small is not None and float(cv2.absdiff(small, last_small).mean()) < 3.0:
            continue
        unique.append(f)
        last_small = small
    return _ocr_frames(unique)


# ==============================================================================
# TRÌNH DUYỆT: MỞ SẴN N TAB RIÊNG BIỆT TỚI TRANG NHẬP CODE
# ==============================================================================
class CodeWebPool:
    _FAST_JS = """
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

    def __init__(self, url: str, num_tabs: int = 12, headless: bool = False):
        self.url = url
        self.num_tabs = max(1, num_tabs)
        self.headless = headless
        self._playwright = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._pages: List[Page] = []
        self._lock = asyncio.Lock()

    def ready_count(self) -> int:
        return len([p for p in self._pages if not p.is_closed()])

    def _on_site(self, page: Page) -> bool:
        return page.url.startswith(self.url.rstrip("/"))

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
            if self._browser and not self._browser.is_connected():
                self._browser = None
                self._context = None
                self._pages = []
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
                self._context = await self._browser.new_context(
                    viewport={"width": 1280, "height": 900}
                )
                self._pages = []

            assert self._context is not None
            self._pages = [p for p in self._pages if not p.is_closed()]
            while len(self._pages) < self.num_tabs:
                self._pages.append(await self._context.new_page())
            await asyncio.gather(*[self._goto_site(p) for p in self._pages])
            logger.info("Đã mở sẵn %d tab tới %s", len(self._pages), self.url)

    async def get_ready_pages(self) -> List[Page]:
        await self.start()
        return [p for p in self._pages if not p.is_closed()]

    async def submit_fast(self, page: Page, code: str, account: str) -> Tuple[str, str]:
        """Trả về (trạng_thái, nội_dung_thông_báo). Trạng thái: success | fail | bad_account | error."""
        try:
            if page.is_closed():
                return "error", "Tab đã bị đóng."
            if not self._on_site(page):
                await page.goto(self.url, wait_until="domcontentloaded", timeout=30000)
            note = await page.evaluate(self._FAST_JS, [code, account])
            if not note:
                return "error", "Không bắt được thông báo (hết thời gian chờ)."
            return classify_result(note), note
        except Exception as exc:
            return "error", f"Lỗi thao tác trình duyệt: {exc}"

    async def close(self) -> None:
        async with self._lock:
            for p in self._pages:
                try:
                    if not p.is_closed():
                        await p.close()
                except Exception:
                    pass
            self._pages = []
            if self._context:
                try:
                    await self._context.close()
                except Exception:
                    pass
                self._context = None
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

    async def recycle(self) -> None:
        """Đóng sạch toàn bộ tab/trình duyệt cũ để giải phóng RAM rồi mở lại sẵn N tab mới."""
        await self.close()
        await self.start()


# ==============================================================================
# ĐIỀU PHỐI: USERBOT TELETHON + NHẬP CODE SONG SONG THEO TAB
# ==============================================================================
class AutomationCoordinator:
    def __init__(self, bot_app: Application):
        self.bot_app = bot_app
        self.web_pool = CodeWebPool(TARGET_URL, num_tabs=NUM_TABS, headless=HEADLESS_BROWSER)
        self.tele_client: Optional[TelegramClient] = None
        self.login_state: Dict[str, object] = {}
        self.ocr_lock = asyncio.Lock()      # OCR dự phòng chạy lần lượt
        self.code_q: asyncio.Queue = asyncio.Queue()  # hàng đợi code chung cho các tab
        self.queued_codes: Set[str] = set()           # code đang nằm trong hàng đợi
        self.session_running = False
        self.active_scans = 0                         # số ảnh/video đang quét (có thể còn đẻ thêm code)
        self.fresh_pending = 0                        # số code mới thêm vào mà chưa được đợt nào nhận
        self.used_codes: Set[str] = set()   # code đã thử, không nhập lại
        self.listening = False
        self.group_entity = None
        self.seen_msg_ids: Set[int] = set()  # tránh quét 1 tin 2 lần (sự kiện + dò dự phòng)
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

    async def warm_up_tabs(self) -> None:
        """Mở sẵn N tab ngay khi bot khởi động."""
        try:
            await self.web_pool.start()
            await self.notify_admin(
                f"🌐 Đã mở sẵn {self.web_pool.ready_count()} tab riêng biệt tới {TARGET_URL}"
            )
        except Exception as exc:
            logger.exception("Không mở được trình duyệt")
            await self.notify_admin(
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
            return True, f"Userbot đang theo dõi nhóm {TARGET_GROUP}."

        if self.tele_client:
            try:
                await self.tele_client.disconnect()
            except Exception:
                pass
            self.tele_client = None
            self.listening = False

        client = TelegramClient(StringSession(session_str), api_id, api_hash)
        await client.connect()

        if not await client.is_user_authorized():
            self.tele_client = client
            return False, "Cần đăng nhập số điện thoại + OTP cho nick Telegram."

        new_session = client.session.save()
        if new_session and new_session != session_str:
            await store.save_session_string(new_session)

        self.tele_client = client
        return await self._attach_group_listener(client)

    async def _attach_group_listener(self, client: TelegramClient) -> Tuple[bool, str]:
        try:
            entity = await client.get_entity(TARGET_GROUP)
        except Exception as exc:
            logger.exception("Không tìm thấy nhóm")
            return False, f"Không tìm thấy nhóm {TARGET_GROUP}: {exc}"

        # Nick phải là thành viên mới nhận được tin mới. Nếu đã ở trong nhóm thì bước này không có tác dụng.
        try:
            await client(JoinChannelRequest(entity))
        except Exception as exc:
            logger.info("Bỏ qua bước tham gia nhóm: %s", exc)

        client.remove_event_handler(self._on_new_group_message)
        client.add_event_handler(self._on_new_group_message, events.NewMessage(chats=entity))
        self.group_entity = entity

        # Ghi nhận các tin cũ để không quét lại, rồi bật bộ dò dự phòng (đề phòng sự kiện tin mới không về)
        try:
            for m in await client.get_messages(entity, limit=10):
                self.seen_msg_ids.add(m.id)
        except Exception as exc:
            logger.warning("Không đọc được tin cũ của nhóm: %s", exc)
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll_group_loop())

        self.listening = True
        title = getattr(entity, "title", None) or TARGET_GROUP
        return True, f"Đang theo dõi nhóm «{title}»."

    async def _poll_group_loop(self) -> None:
        """Cứ 3 giây hỏi lại nhóm xem có tin mới chưa; bổ sung cho bộ nghe sự kiện."""
        while True:
            await asyncio.sleep(3)
            client, entity = self.tele_client, self.group_entity
            if not client or not entity or not client.is_connected():
                continue
            try:
                msgs = await client.get_messages(entity, limit=8)
            except Exception as exc:
                logger.warning("Dò tin nhóm lỗi: %s", exc)
                continue
            for m in sorted(msgs, key=lambda x: x.id):
                if m.id not in self.seen_msg_ids:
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

    async def _on_new_group_message(self, event: events.NewMessage.Event) -> None:
        await self._safe_process(event.message)

    async def _process_message(self, msg) -> None:
        if not msg:
            return
        if msg.id in self.seen_msg_ids:
            return
        self.seen_msg_ids.add(msg.id)
        start_ts = time.monotonic()
        kind = self._detect_media_kind(msg)
        text = (getattr(msg, "raw_text", "") or "").strip()
        text_codes = parse_candidate_codes(text.splitlines(), allow_fallback=False) if text else []
        logger.info("Tin mới trong nhóm: id=%s media=%s code_trong_chu=%d", msg.id, kind, len(text_codes))

        if not kind and not text_codes:
            return

        if text_codes:
            await self.announce_and_add(text_codes, "tin nhắn chữ", start_ts)
        if not kind:
            return

        label_vi = "hình ảnh" if kind == "image" else "video"
        self.spawn(self.notify_admin(f"📥 Phát hiện {label_vi} mới trong nhóm, đang tải và quét code..."))

        if kind == "image":
            data = await msg.download_media(file=bytes)  # tải thẳng vào RAM, không ghi đĩa
            logger.info("Tải ảnh xong sau %.2fs", time.monotonic() - start_ts)
            if not data:
                self.spawn(self.notify_admin("⚠️ Không tải được hình ảnh từ nhóm Telegram."))
                return
            await self.scan_image_bytes(data, start_ts)
        else:
            with tempfile.TemporaryDirectory() as tmpdir:
                media_path = await msg.download_media(file=os.path.join(tmpdir, "media.mp4"))
                if not media_path or not os.path.exists(media_path):
                    self.spawn(self.notify_admin("⚠️ Không tải được video từ nhóm Telegram."))
                    return
                logger.info("Tải video xong sau %.2fs", time.monotonic() - start_ts)
                await self.scan_video_file(media_path, start_ts)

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

    async def scan_image_streaming(self, img: np.ndarray, start_ts: float) -> List[str]:
        loop = asyncio.get_running_loop()
        boxes = await asyncio.to_thread(find_text_boxes, img)
        logger.info("Tìm thấy %d dòng chữ sau %.2fs", len(boxes), time.monotonic() - start_ts)
        found: List[str] = []
        futs = [loop.run_in_executor(_ocr_pool, ocr_line, img, b) for b in boxes]
        for fut in asyncio.as_completed(futs):
            try:
                text = await fut
            except Exception:
                continue
            for c in parse_candidate_codes([text], allow_fallback=False):
                if c not in found:
                    found.append(c)
                    logger.info("Code %s sau %.2fs", c, time.monotonic() - start_ts)
                    await self.add_codes([c])   # nhập NGAY, không chờ các dòng khác
        if found:
            self.spawn(
                self.notify_admin(
                    f"✅ Quét xong sau {time.monotonic() - start_ts:.2f}s: {len(found)} code\n"
                    + "\n".join(found)
                )
            )
        return found

    async def scan_image_bytes(self, data: bytes, start_ts: float) -> None:
        """
        Quét từng dòng màu vàng và đẩy code vào hàng đợi ngay lập tức;
        nếu không có dòng vàng nào thì mới chạy các lượt quét dự phòng.
        """
        self.active_scans += 1
        self._ensure_session()  # bật sẵn các tab chờ code ngay từ lúc bắt đầu quét
        try:
            img = await asyncio.to_thread(decode_image, data)
            if img is None:
                self.spawn(self.notify_admin("⚠️ Không đọc được file ảnh."))
                return

            streamed = await self.scan_image_streaming(img, start_ts)
            if streamed:
                return

            found: List[str] = []
            raw_all: List[str] = []
            batches = 0
            passes = [
                ("band1", lambda im: ocr_pass_band(im, 0.0, 0.40)),
                ("band2", lambda im: ocr_pass_band(im, 0.30, 0.70)),
                ("band3", lambda im: ocr_pass_band(im, 0.60, 1.0)),
                ("tiles", ocr_pass_tiles),
                ("enhanced", ocr_pass_enhanced),
            ]
            for name, fn in passes:
                if name in ("tiles", "enhanced") and found:
                    continue  # các dải đã có code thì bỏ các lượt dự phòng cho nhanh
                async with self.ocr_lock:
                    lines = await asyncio.to_thread(fn, img)
                raw_all.extend(lines)
                new = [c for c in parse_candidate_codes(raw_all, allow_fallback=False) if c not in found]
                logger.info("Lượt OCR %s xong sau %.2fs: %d code mới", name, time.monotonic() - start_ts, len(new))
                if new:
                    found.extend(new)
                    batches += 1
                    await self.announce_and_add(new, "hình ảnh", start_ts, extra=batches > 1)

            if not found:
                sample_raw = ", ".join(raw_all[:15]) if raw_all else "Không đọc được chữ nào"
                self.spawn(
                    self.notify_admin(
                        f"❌ Quét hình ảnh xong sau {time.monotonic() - start_ts:.2f}s nhưng không thấy code hợp lệ.\n"
                        f"• Chữ OCR đọc được: {sample_raw}"
                    )
                )
            elif batches > 1:
                self.spawn(self.notify_admin(f"🧮 Tổng cộng quét được {len(found)} code từ hình ảnh."))
        finally:
            self.active_scans -= 1

    async def scan_video_file(self, media_path: str, start_ts: float) -> None:
        self.active_scans += 1
        self._ensure_session()
        try:
            async with self.ocr_lock:
                codes, raw_lines = await asyncio.to_thread(extract_codes_from_video, media_path)
            if not codes:
                sample_raw = ", ".join(raw_lines[:15]) if raw_lines else "Không đọc được chữ nào"
                self.spawn(
                    self.notify_admin(
                        f"❌ Quét video xong sau {time.monotonic() - start_ts:.2f}s nhưng không thấy code hợp lệ.\n"
                        f"• Chữ OCR đọc được: {sample_raw}"
                    )
                )
                return
            await self.announce_and_add(codes, "video", start_ts)
        finally:
            self.active_scans -= 1

    async def announce_and_add(
        self, codes: List[str], label_vi: str, start_ts: float, extra: bool = False
    ) -> None:
        elapsed = time.monotonic() - start_ts
        lst = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(codes))
        if extra:
            head = f"➕ Quét bổ sung thêm {len(codes)} code (sau {elapsed:.2f}s)"
        else:
            head = f"✅ Quét {label_vi} xong sau {elapsed:.2f}s — lấy được {len(codes)} code"
        self.spawn(self.notify_admin(f"{head}:\n{lst}\n\nĐang nhập lên {TARGET_URL} ..."))
        await self.add_codes(codes)

    # ------------------------------ Nhập code -------------------------------
    async def add_codes(self, codes: List[str]) -> None:
        """Đẩy code vào hàng đợi; quét ra code nào là các tab đang chờ nhập ngay code đó."""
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
        did_run = False
        try:
            while True:
                ran = await self._redeem_round()
                if not ran:
                    break
                did_run = True
                # Chỉ chạy đợt mới khi có code MỚI về trong lúc đợt cũ đang kết thúc.
                # Code dư của đợt cũ giữ nguyên trong hàng đợi, chờ đợt sau.
                if self.fresh_pending <= 0 or self.code_q.empty():
                    break
        except Exception as exc:
            logger.exception("Lỗi đợt nhập code")
            self.spawn(self.notify_admin(f"❌ Lỗi khi nhập code: {exc}"))
        finally:
            self.session_running = False
            if did_run:
                try:
                    logger.info("Xong đợt nhập code -> đóng tab cũ và mở lại sẵn %d tab mới...", self.web_pool.num_tabs)
                    await self.web_pool.recycle()
                except Exception as exc:
                    logger.exception("Lỗi khi mở lại tab sau đợt nhập code")
                    self.spawn(self.notify_admin(f"⚠️ Đã đóng tab cũ nhưng mở lại tab mới bị lỗi: {exc}"))

    async def _redeem_round(self) -> bool:
        """
        1 đợt: mỗi TK chỉ được nhập tối đa 1 code.
        Các tab lấy TK lần lượt, code nào quét ra là tab rảnh nhập ngay.
        """
        accounts = await store.load_accounts()
        if not accounts:
            if self.queued_codes:
                self.spawn(
                    self.notify_admin(
                        "⚠️ Không còn tài khoản nào chờ nhập code. "
                        "Bấm '➕ Đăng ký thêm TK nhập code' để thêm TK.\n"
                        f"🎟️ Code đang giữ lại: {', '.join(sorted(self.queued_codes))}"
                    )
                )
            return False

        try:
            pages = await self.web_pool.get_ready_pages()
        except Exception as exc:
            self.spawn(self.notify_admin(f"❌ Không dùng được trình duyệt/tab: {exc}"))
            return False
        if not pages:
            self.spawn(self.notify_admin("❌ Không có tab nào sẵn sàng."))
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
        # Hết đợt: code còn dư coi là "cũ", chỉ code mới về sau mới kích hoạt đợt mới.
        self.fresh_pending = 0

        leftover = sorted(self.queued_codes)
        if not any(stats.values()) and not leftover:
            return True
        remaining_accounts = await store.load_accounts()

        lines = ["📊 TỔNG KẾT ĐỢT NHẬP CODE"]
        lines.append(f"✅ Thành công: {len(stats['success'])}")
        for acc, code in stats["success"]:
            lines.append(f"   • {acc} ← {code}")
        lines.append(f"❌ Nhập thất bại (TK chờ đợt sau): {len(stats['fail'])}")
        if stats["bad_account"]:
            lines.append(
                "🚫 TK bị web từ chối (giữ lại trong danh sách chờ): "
                + ", ".join(sorted(set(stats["bad_account"])))
            )
        if stats["error"]:
            lines.append(f"⚠️ Lỗi/không rõ kết quả: {len(stats['error'])}")
        lines.append(f"👥 TK còn chờ nhập code: {len(remaining_accounts)}")
        if leftover:
            lines.append(f"🎟️ Code còn dư (nhập ở đợt sau): {', '.join(leftover)}")
        self.spawn(self.notify_admin("\n".join(lines)))
        return True

    async def _next_code(self) -> Optional[Tuple[str, int]]:
        """Lấy code kế tiếp. Hàng đợi tạm hết mà ảnh vẫn đang quét thì chờ code mới ra."""
        while True:
            try:
                return self.code_q.get_nowait()
            except asyncio.QueueEmpty:
                if self.active_scans <= 0:
                    return None
                await asyncio.sleep(0.05)

    async def _tab_worker(
        self,
        tab_no: int,
        page: Page,
        acc_q: "asyncio.Queue",
        stats: Dict[str, list],
    ) -> None:
        """
        Mỗi lượt: lấy 1 TK -> chờ 1 code -> nhập đúng 1 lần -> sang TK kế tiếp.
        Thành công: xóa TK. Thất bại: giữ TK, chờ đợt sau.
        """
        while True:
            try:
                account = acc_q.get_nowait()
            except asyncio.QueueEmpty:
                return

            item = await self._next_code()
            if item is None:
                return  # hết code và không còn ảnh nào đang quét, TK giữ nguyên
            code, attempt = item

            status, note = await self.web_pool.submit_fast(page, code, account)
            self.spawn(store.insert_scan_log(account, code, f"[{status}] {note}"))

            if status == "success":
                self.used_codes.add(code)
                self.queued_codes.discard(code)
                stats["success"].append((account, code))
                self.spawn(store.remove_account(account))
                self.spawn(
                    self.notify_admin(
                        f"✅ THÀNH CÔNG [Tab {tab_no}]\n"
                        f"• Tài khoản: {account}\n"
                        f"• Mã code: {code}\n"
                        f"• Web báo: {note}\n"
                        f"→ Đã xóa TK này khỏi danh sách chờ nhập code."
                    )
                )

            elif status == "fail":
                self.used_codes.add(code)
                self.queued_codes.discard(code)
                stats["fail"].append((account, code, note))
                self.spawn(
                    self.notify_admin(
                        f"❌ THẤT BẠI [Tab {tab_no}]\n"
                        f"• Tài khoản: {account}\n"
                        f"• Mã code: {code}\n"
                        f"• Web báo: {note}\n"
                        f"→ TK giữ lại, chờ đợt code sau."
                    )
                )

            elif status == "bad_account":
                self.code_q.put_nowait((code, attempt))  # không đốt code, trả lại cho TK khác
                stats["bad_account"].append(account)
                self.spawn(
                    self.notify_admin(
                        f"🚫 [Tab {tab_no}] Web từ chối TK {account}: {note}\n"
                        f"→ Giữ TK trong danh sách chờ, code {code} chuyển cho TK khác."
                    )
                )

            else:  # error
                stats["error"].append((account, code, note))
                if attempt < 1:
                    self.code_q.put_nowait((code, attempt + 1))  # thử lại 1 lần với TK khác
                else:
                    self.used_codes.add(code)
                    self.queued_codes.discard(code)
                self.spawn(
                    self.notify_admin(
                        f"⚠️ [Tab {tab_no}] Chưa rõ kết quả\n"
                        f"• TK: {account}\n• Code: {code}\n• Ghi chú: {note}"
                    )
                )
                try:  # làm mới tab để lần sau không bị kẹt popup cũ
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
                InlineKeyboardButton("➕ Đăng ký thêm TK nhập code", callback_data="reg_accounts"),
            ],
            [
                InlineKeyboardButton("📋 Xem danh sách TK", callback_data="list_accounts"),
                InlineKeyboardButton("🗑️ Xóa toàn bộ TK", callback_data="clear_accounts"),
            ],
        ]
    )


def is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id == ADMIN_ID)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    coord: AutomationCoordinator = context.bot_data["coord"]
    ok, status_msg = await coord.start_userbot_if_ready()
    accs = await store.load_accounts()
    db_mode = "PostgreSQL" if store.use_pg else "SQLite Fallback"
    text = (
        "🤖 BOT QUÉT VIDEO & HÌNH ẢNH TỰ ĐỘNG\n"
        f"• Lưu trữ dữ liệu: {db_mode}\n"
        f"• Nhóm theo dõi: {TARGET_GROUP}\n"
        f"• Trang nhập code: {TARGET_URL}\n"
        f"• Tab đã mở sẵn: {coord.web_pool.ready_count()}/{NUM_TABS}\n"
        f"• Trạng thái Tele: {status_msg} ({'OK' if ok else 'Chưa xong'})\n"
        f"• Số TK chờ nhập code: {len(accs)}\n\n"
        "Chọn chức năng bên dưới:"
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

    data = query.data
    try:
        if data == "setup_tele":
            coord.login_state["step"] = "wait_api_id"
            await query.message.reply_text(
                "Bước 1/3: Nhập api_id của nick Telegram (chỉ gồm chữ số, lấy tại my.telegram.org):"
            )

        elif data == "reg_accounts":
            coord.login_state["step"] = "wait_accounts"
            existing_count = len(await store.load_accounts())
            await query.message.reply_text(
                f"Hiện đang có {existing_count} tài khoản chờ nhập code.\n"
                "Gửi thêm danh sách tài khoản mới để nối tiếp vào danh sách "
                "(mỗi dòng 1 tài khoản, không làm mất các TK đang chờ):"
            )

        elif data == "list_accounts":
            accs = await store.load_accounts()
            if not accs:
                await query.message.reply_text("Chưa có tài khoản nào đang chờ nhập code.")
            else:
                body = "\n".join(f"{i + 1}. {a}" for i, a in enumerate(accs))
                await query.message.reply_text(f"📋 Danh sách TK chờ nhập code ({len(accs)}):\n{body}")

        elif data == "clear_accounts":
            await store.clear_accounts()
            await query.message.reply_text(
                "🗑️ Đã xóa toàn bộ danh sách tài khoản chờ nhập code.",
                reply_markup=main_menu_keyboard(),
            )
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

    if step == "wait_accounts":
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        added, all_accs = await store.append_accounts(lines)
        coord.login_state.pop("step", None)
        added_str = "\n".join(f"• {x}" for x in added) if added else "(Không có TK mới — tất cả đã tồn tại)"
        await update.message.reply_text(
            f"✅ Đã thêm {len(added)} tài khoản mới (tổng đang chờ: {len(all_accs)} TK):\n{added_str}",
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


async def on_admin_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin gửi ảnh/video thẳng cho bot để quét và nhập code ngay (dùng để thử, không cần chờ nhóm)."""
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

    await msg.reply_text("📥 Đã nhận file, đang quét code...")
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
    ok, msg = await coord._attach_group_listener(client)
    coord.spawn(coord.web_pool.start())
    await update.message.reply_text(
        f"✅ Đăng nhập & lưu session thành công! {msg}"
        + ("" if ok else "\n⚠️ Chưa gắn được bộ theo dõi nhóm, hãy kiểm tra TARGET_GROUP."),
        reply_markup=main_menu_keyboard(),
    )


async def post_init(app: Application) -> None:
    await store.init_db()
    coord = AutomationCoordinator(app)
    app.bot_data["coord"] = coord

    # Mở sẵn các tab ngay khi bot chạy (không cần chờ đăng nhập Telegram)
    coord.spawn(coord.warm_up_tabs())
    coord.spawn(asyncio.to_thread(warm_up_ocr))  # nạp sẵn mô hình OCR trên từng luồng để không bị giật lần đầu

    ok, msg = await coord.start_userbot_if_ready()
    await coord.notify_admin(f"🚀 Bot đã khởi động.\n• Trạng thái: {msg} (Ready={ok})")


async def post_shutdown(app: Application) -> None:
    coord: Optional[AutomationCoordinator] = app.bot_data.get("coord")
    if coord:
        tasks = set(coord._bg_tasks)
        if coord._poll_task and not coord._poll_task.done():
            coord._poll_task.cancel()
            tasks.add(coord._poll_task)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await coord.web_pool.close()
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
