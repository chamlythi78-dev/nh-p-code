import asyncio
import logging
import os
import re
import tempfile
import time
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
TARGET_GROUP = os.getenv("TARGET_GROUP", "https://t.me/hocvienbaogame")
TARGET_URL = os.getenv("TARGET_URL", "https://code8k8k.vip/")
NUM_TABS = int(os.getenv("NUM_TABS", "6"))
HEADLESS_BROWSER = os.getenv("HEADLESS_BROWSER", "false").lower() == "true"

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
ocr_engine = RapidOCR()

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
    result, _ = ocr_engine(img)
    if result:
        for item in result:
            if len(item) >= 2 and item[1]:
                txt = str(item[1]).strip()
                if txt:
                    out.append(txt)


def _ocr_frames(frames: List[np.ndarray], deep: bool) -> Tuple[List[str], List[str]]:
    """
    Quét TOÀN BỘ khung hình (trước đây bị cắt mất 30% phía trên nên bỏ sót các ô code),
    cộng thêm 2 cột trái/phải phóng to để đọc chữ nhỏ.
    deep=True (ảnh): thêm bản tăng tương phản.
    """
    raw_lines: List[str] = []
    for frame in frames:
        if frame is None or frame.size == 0:
            continue
        h, w = frame.shape[:2]
        regions = [
            frame,
            frame[:, : int(w * 0.36)],
            frame[:, int(w * 0.64):],
        ]
        for reg in regions:
            if reg.size == 0:
                continue
            up = _upscale(reg)
            _run_ocr(up, raw_lines)
            if deep:
                _run_ocr(_enhance(up), raw_lines)

    codes = parse_candidate_codes(raw_lines)
    return codes, raw_lines


def extract_codes_from_image(image_path: str) -> Tuple[List[str], List[str]]:
    img = cv2.imread(image_path)
    if img is None:
        return [], []
    return _ocr_frames([img], deep=True)


def _read_video_frames(video_path: str, n: int = 10) -> List[np.ndarray]:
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
    return _ocr_frames(unique, deep=False)


# ==============================================================================
# TRÌNH DUYỆT: MỞ SẴN N TAB RIÊNG BIỆT TỚI TRANG NHẬP CODE
# ==============================================================================
class CodeWebPool:
    def __init__(self, url: str, num_tabs: int = 6, headless: bool = False):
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
                    args=["--disable-blink-features=AutomationControlled"],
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

    async def _dismiss_popup(self, page: Page) -> None:
        for sel in (".swal2-confirm", "button:has-text('OK')"):
            try:
                btn = page.locator(sel).first
                if await btn.count() > 0 and await btn.is_visible():
                    await btn.click(timeout=1500)
                    await asyncio.sleep(0.15)
            except Exception:
                pass

    async def submit_on_page(self, page: Page, code: str, account: str) -> Tuple[str, str]:
        """Trả về (trạng_thái, nội_dung_thông_báo). Trạng thái: success | fail | bad_account | error."""
        try:
            if page.is_closed():
                return "error", "Tab đã bị đóng."
            if not self._on_site(page):
                await page.goto(self.url, wait_until="domcontentloaded", timeout=30000)

            await self._dismiss_popup(page)

            code_input = page.locator(
                "input[placeholder*='code' i], input[placeholder*='mã' i]"
            ).first
            if await code_input.count() == 0:
                code_input = page.locator("input[type='text'], input:not([type])").nth(0)

            acc_input = page.locator(
                "input[placeholder*='tài khoản' i], input[placeholder*='account' i]"
            ).first
            if await acc_input.count() == 0:
                acc_input = page.locator("input[type='text'], input:not([type])").nth(1)

            await code_input.click()
            await code_input.fill("")
            await code_input.fill(code)

            await acc_input.click()
            await acc_input.fill("")
            await acc_input.fill(account)

            submit_btn = page.locator(
                "button:has-text('Kiểm Tra Code'), input[value*='Kiểm Tra Code'], button[type='submit']"
            ).first
            if await submit_btn.count() > 0:
                await submit_btn.click()
            else:
                await acc_input.press("Enter")

            note = await self._wait_for_result_text(page, timeout_sec=8.0)
            await self._dismiss_popup(page)  # trả tab về trạng thái sẵn sàng cho lần nhập sau

            if not note:
                return "error", "Không bắt được nội dung thông báo trên trang (hết thời gian chờ)."
            return classify_result(note), note
        except Exception as exc:
            logger.exception("Lỗi khi nhập code=%s cho tk=%s", code, account)
            return "error", f"Lỗi thao tác trình duyệt: {exc}"

    async def _wait_for_result_text(self, page: Page, timeout_sec: float = 8.0) -> str:
        deadline = time.monotonic() + timeout_sec
        candidate_selectors = [
            ".swal2-popup",
            "[role='dialog']",
            ".modal.show",
            ".modal-content",
            ".ant-modal-content",
            ".van-dialog",
            ".toast-body",
        ]
        while time.monotonic() < deadline:
            for sel in candidate_selectors:
                loc = page.locator(sel).last
                if await loc.count() > 0 and await loc.is_visible():
                    txt = (await loc.inner_text()).strip()
                    lines = [
                        ln.strip()
                        for ln in txt.splitlines()
                        if ln.strip() and ln.strip().upper() != "OK"
                    ]
                    if lines:
                        return " | ".join(lines)
            await asyncio.sleep(0.2)

        body_txt = (await page.locator("body").inner_text()).strip()
        for kw in ["Thất bại", "Thành công", "Lỗi", "không tồn tại", "hết hạn", "đã sử dụng"]:
            if kw.lower() in body_txt.lower():
                for ln in body_txt.splitlines():
                    if kw.lower() in ln.lower():
                        return ln.strip()
        return ""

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
            self._pages = []


# ==============================================================================
# ĐIỀU PHỐI: USERBOT TELETHON + NHẬP CODE SONG SONG THEO TAB
# ==============================================================================
class AutomationCoordinator:
    def __init__(self, bot_app: Application):
        self.bot_app = bot_app
        self.web_pool = CodeWebPool(TARGET_URL, num_tabs=NUM_TABS, headless=HEADLESS_BROWSER)
        self.tele_client: Optional[TelegramClient] = None
        self.login_state: Dict[str, object] = {}
        self.ocr_lock = asyncio.Lock()      # OCR chạy lần lượt
        self.redeem_lock = asyncio.Lock()   # mỗi lần chỉ 1 đợt nhập code (tránh 2 đợt tranh TK)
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
        kind = self._detect_media_kind(msg)
        text = (getattr(msg, "raw_text", "") or "").strip()
        text_codes = parse_candidate_codes(text.splitlines(), allow_fallback=False) if text else []
        logger.info("Tin mới trong nhóm: id=%s media=%s code_trong_chu=%d", msg.id, kind, len(text_codes))

        if not kind and not text_codes:
            return

        start_ts = time.monotonic()
        label_vi = {"image": "hình ảnh", "video": "video"}.get(kind or "", "tin nhắn chữ")

        if not kind:
            await self.report_and_redeem(list(text_codes), [], label_vi, start_ts)
            return

        await self.notify_admin(f"📥 Phát hiện {label_vi} mới trong nhóm, đang tải và quét code...")
        with tempfile.TemporaryDirectory() as tmpdir:
            ext = ".jpg" if kind == "image" else ".mp4"
            media_path = await msg.download_media(file=os.path.join(tmpdir, f"media{ext}"))
            if not media_path or not os.path.exists(media_path):
                await self.notify_admin(f"⚠️ Không tải được {label_vi} từ nhóm Telegram.")
                return
            await self.scan_file_and_redeem(media_path, kind, text_codes, start_ts)

    async def scan_file_and_redeem(
        self, media_path: str, kind: str, extra_codes: List[str], start_ts: float
    ) -> None:
        label_vi = "hình ảnh" if kind == "image" else "video"
        async with self.ocr_lock:
            if kind == "image":
                ocr_codes, raw_lines = await asyncio.to_thread(extract_codes_from_image, media_path)
            else:
                ocr_codes, raw_lines = await asyncio.to_thread(extract_codes_from_video, media_path)
        codes = list(extra_codes)
        for c in ocr_codes:
            if c not in codes:
                codes.append(c)
        await self.report_and_redeem(codes, raw_lines, label_vi, start_ts)

    async def report_and_redeem(
        self, codes: List[str], raw_lines: List[str], label_vi: str, start_ts: float
    ) -> None:
        elapsed = time.monotonic() - start_ts
        if not codes:
            sample_raw = ", ".join(raw_lines[:15]) if raw_lines else "Không đọc được chữ nào"
            await self.notify_admin(
                f"❌ Quét {label_vi} xong sau {elapsed:.2f}s nhưng không lọc ra code hợp lệ.\n"
                f"• Chữ OCR đọc được: {sample_raw}"
            )
            return

        code_list_str = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(codes))
        await self.notify_admin(
            f"✅ Quét {label_vi} xong sau {elapsed:.2f}s — lấy được {len(codes)} code:\n{code_list_str}\n\n"
            f"Đang vào {TARGET_URL} để nhập..."
        )
        await self.redeem_codes(codes)

    # ------------------------------ Nhập code -------------------------------
    async def redeem_codes(self, codes: List[str]) -> None:
        async with self.redeem_lock:
            fresh = [c for c in codes if c not in self.used_codes]
            if not fresh:
                await self.notify_admin("ℹ️ Tất cả code này đã được nhập trước đó, bỏ qua.")
                return

            accounts = await store.load_accounts()
            if not accounts:
                await self.notify_admin(
                    "⚠️ Không còn tài khoản nào chờ nhập code. "
                    "Bấm '➕ Đăng ký thêm TK nhập code' để thêm TK."
                )
                return

            try:
                pages = await self.web_pool.get_ready_pages()
            except Exception as exc:
                await self.notify_admin(f"❌ Không dùng được trình duyệt/tab: {exc}")
                return
            if not pages:
                await self.notify_admin("❌ Không có tab nào sẵn sàng.")
                return

            code_q: asyncio.Queue = asyncio.Queue()
            for c in fresh:
                code_q.put_nowait((c, 0))
            acc_q: asyncio.Queue = asyncio.Queue()
            for a in accounts:
                acc_q.put_nowait(a)

            stats: Dict[str, list] = {
                "success": [], "fail": [], "bad_account": [], "error": [],
            }
            n_workers = min(len(pages), len(accounts))
            await self.notify_admin(
                f"⚡ Bắt đầu nhập {len(fresh)} code cho {len(accounts)} TK bằng {n_workers} tab song song..."
            )

            await asyncio.gather(
                *[
                    self._tab_worker(i + 1, pages[i], code_q, acc_q, stats)
                    for i in range(n_workers)
                ],
                return_exceptions=True,
            )

            leftover: List[str] = []
            while not code_q.empty():
                leftover.append(code_q.get_nowait()[0])
            remaining_accounts = await store.load_accounts()

            lines = ["📊 TỔNG KẾT ĐỢT NHẬP CODE"]
            lines.append(f"✅ Thành công: {len(stats['success'])}")
            for acc, code in stats["success"]:
                lines.append(f"   • {acc} ← {code}")
            lines.append(f"❌ Code lỗi/đã dùng: {len(stats['fail'])}")
            if stats["bad_account"]:
                lines.append(
                    "🚫 TK bị web từ chối (giữ lại trong danh sách chờ): "
                    + ", ".join(sorted(set(stats["bad_account"])))
                )
            if stats["error"]:
                lines.append(f"⚠️ Lỗi/không rõ kết quả: {len(stats['error'])}")
            lines.append(f"👥 TK còn chờ nhập code: {len(remaining_accounts)}")
            if leftover:
                lines.append(f"🎟️ Code chưa dùng tới (hết TK): {', '.join(leftover)}")
            await self.notify_admin("\n".join(lines))

    async def _tab_worker(
        self,
        tab_no: int,
        page: Page,
        code_q: "asyncio.Queue",
        acc_q: "asyncio.Queue",
        stats: Dict[str, list],
    ) -> None:
        """
        Mỗi tab nhận 1 TK. Lấy code từ hàng đợi chung nhập cho TK đó;
        thành công thì xóa TK khỏi danh sách chờ rồi nhận TK kế tiếp,
        code lỗi thì thử ngay code tiếp theo cho cùng TK.
        """
        while True:
            try:
                account = acc_q.get_nowait()
            except asyncio.QueueEmpty:
                return

            while True:
                try:
                    code, attempt = code_q.get_nowait()
                except asyncio.QueueEmpty:
                    return  # hết code, TK này vẫn giữ nguyên trong danh sách chờ

                status, note = await self.web_pool.submit_on_page(page, code, account)
                try:
                    await store.insert_scan_log(account, code, f"[{status}] {note}")
                except Exception:
                    logger.exception("Không ghi được log")

                if status == "success":
                    self.used_codes.add(code)
                    stats["success"].append((account, code))
                    try:
                        await store.remove_account(account)
                    except Exception:
                        logger.exception("Không xóa được TK %s", account)
                    await self.notify_admin(
                        f"✅ THÀNH CÔNG [Tab {tab_no}]\n"
                        f"• Tài khoản: {account}\n"
                        f"• Mã code: {code}\n"
                        f"• Web báo: {note}\n"
                        f"→ Đã xóa TK này khỏi danh sách chờ nhập code."
                    )
                    break  # sang TK kế tiếp

                if status == "fail":
                    self.used_codes.add(code)
                    stats["fail"].append((account, code, note))
                    await self.notify_admin(
                        f"❌ THẤT BẠI [Tab {tab_no}]\n"
                        f"• Tài khoản: {account}\n"
                        f"• Mã code: {code}\n"
                        f"• Web báo: {note}\n"
                        f"→ Thử code kế tiếp cho TK này."
                    )
                    continue  # code hỏng, thử code kế tiếp cho cùng TK

                if status == "bad_account":
                    code_q.put_nowait((code, attempt))  # không đốt code, trả lại cho TK khác
                    stats["bad_account"].append(account)
                    await self.notify_admin(
                        f"🚫 [Tab {tab_no}] Web từ chối TK {account}: {note}\n"
                        f"→ Giữ TK trong danh sách chờ, code {code} chuyển cho TK khác."
                    )
                    break  # sang TK kế tiếp

                # status == "error"
                stats["error"].append((account, code, note))
                if attempt < 1:
                    code_q.put_nowait((code, attempt + 1))
                else:
                    self.used_codes.add(code)
                await self.notify_admin(
                    f"⚠️ [Tab {tab_no}] Chưa rõ kết quả\n"
                    f"• TK: {account}\n• Code: {code}\n• Ghi chú: {note}"
                )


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

    ok, msg = await coord.start_userbot_if_ready()
    await coord.notify_admin(f"🚀 Bot đã khởi động.\n• Trạng thái: {msg} (Ready={ok})")


async def post_shutdown(app: Application) -> None:
    coord: Optional[AutomationCoordinator] = app.bot_data.get("coord")
    if coord:
        await coord.web_pool.close()
        if coord.tele_client:
            await coord.tele_client.disconnect()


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
