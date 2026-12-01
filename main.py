import asyncio
import logging
import os
import re
import tempfile
import time
from typing import Dict, List, Optional, Tuple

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

# ==============================================================================
# CẤU HÌNH TRỰC TIẾP / BIẾN MÔI TRƯỜNG
# ==============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "9006171433:AAFzN9cgwEN4OLzHm2k1I37Mi4xy6VEDBKo")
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


# ==============================================================================
# LỚP LƯU TRỮ POSTGRESQL (CỘNG DỒN TÀI KHOẢN, KHÔNG MẤT DỮ LIỆU KHI SỬA CODE)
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
                        """
                        UPDATE tele_config
                        SET session_string = %s, updated_at = NOW()
                        WHERE id = 1;
                        """,
                        (session_string,),
                    )
        else:
            with self._connect_sqlite() as conn:
                conn.execute(
                    "UPDATE tele_config SET session_string = ? WHERE id = 1",
                    (session_string,),
                )
                conn.commit()

    def append_accounts_sync(self, new_accounts: List[str]) -> Tuple[List[str], List[str]]:
        """
        Thêm tài khoản mới vào cuối danh sách hiện có mà KHÔNG xóa các tài khoản đã đăng ký trước đó.
        Trả về: (danh_sach_them_moi, toan_bo_danh_sach_hien_tai)
        """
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

        start_order = len(existing)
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
                        """
                        INSERT OR IGNORE INTO code_accounts (account_name, sort_order)
                        VALUES (?, ?)
                        """,
                        (acc, start_order + offset),
                    )
                conn.commit()

        return added, self.load_accounts_sync()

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
# QUÉT CẢ VIDEO VÀ HÌNH ẢNH NHANH & TRÍCH XUẤT CODE
# ==============================================================================
ocr_engine = RapidOCR()


def _ocr_frames(frames: List[np.ndarray]) -> Tuple[List[str], List[str]]:
    raw_lines: List[str] = []
    for frame in frames:
        if frame is None or frame.size == 0:
            continue
        h, w = frame.shape[:2]
        regions = [
            frame,
            frame[int(h * 0.30) : h, 0:w],
        ]
        for reg in regions:
            if reg is None or reg.size == 0:
                continue
            up = cv2.resize(reg, None, fx=1.6, fy=1.6, interpolation=cv2.INTER_CUBIC)
            result, _ = ocr_engine(up)
            if result:
                for item in result:
                    if len(item) >= 2 and item[1]:
                        txt = str(item[1]).strip()
                        if txt:
                            raw_lines.append(txt)

    codes = parse_candidate_codes(raw_lines)
    return codes, raw_lines


def extract_codes_from_image(image_path: str) -> Tuple[List[str], List[str]]:
    img = cv2.imread(image_path)
    if img is None:
        return [], []
    return _ocr_frames([img])


def extract_codes_from_video(video_path: str) -> Tuple[List[str], List[str]]:
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return [], []

    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    frames_to_scan: List[np.ndarray] = []

    if total_frames > 0:
        ratios = [0.25, 0.50, 0.75, 0.88, 0.95, 0.99]
        indices = sorted(
            {min(total_frames - 1, max(0, int(total_frames * r))) for r in ratios}
        )
        for idx in indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            if ok and frame is not None:
                frames_to_scan.append(frame)
    else:
        while True:
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            frames_to_scan.append(frame)
        if len(frames_to_scan) > 6:
            frames_to_scan = [
                frames_to_scan[int(len(frames_to_scan) * 0.3)],
                frames_to_scan[int(len(frames_to_scan) * 0.6)],
                frames_to_scan[int(len(frames_to_scan) * 0.8)],
                frames_to_scan[int(len(frames_to_scan) * 0.92)],
                frames_to_scan[-2],
                frames_to_scan[-1],
            ]

    cap.release()
    if not frames_to_scan:
        return [], []
    return _ocr_frames(frames_to_scan)


def parse_candidate_codes(texts: List[str]) -> List[str]:
    ignore_words = {
        "8KBET",
        "NHAPCODE",
        "KIEMTRACODE",
        "TAIKHOAN",
        "MACODE",
        "TRANGNHAPCODE",
        "THANG",
        "THATBAI",
        "THANHCONG",
        "CODE",
        "FREE",
        "VIP",
        "WIN",
        "THIENTUONG",
        "GIAITRI",
        "CHOBAN",
        "THEODOI",
        "THEM",
    }
    found: List[str] = []
    seen = set()

    for line in texts:
        tokens = re.split(r"[\s,|;/\\:]+", line)
        for tok in tokens:
            cleaned = re.sub(r"[^A-Za-z0-9]", "", tok)
            if 4 <= len(cleaned) <= 24:
                if cleaned.upper() in ignore_words:
                    continue
                if cleaned not in seen:
                    seen.add(cleaned)
                    found.append(cleaned)
    return found


# ==============================================================================
# TRÌNH DUYỆT SẴN 5-6 TAB CHO https://code8k8k.vip/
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

    async def start(self) -> None:
        async with self._lock:
            if self._browser:
                return
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(
                headless=self.headless,
                args=["--disable-blink-features=AutomationControlled"],
            )
            self._context = await self._browser.new_context(
                viewport={"width": 1280, "height": 900}
            )
            self._pages = []
            for _ in range(self.num_tabs):
                page = await self._context.new_page()
                await page.goto(self.url, wait_until="domcontentloaded", timeout=30000)
                self._pages.append(page)
            logger.info("Đã mở sẵn %d tab tới %s", len(self._pages), self.url)

    async def ensure_ready_pages(self, count: int) -> List[Page]:
        await self.start()
        assert self._context is not None
        while len(self._pages) < count:
            page = await self._context.new_page()
            await page.goto(self.url, wait_until="domcontentloaded", timeout=30000)
            self._pages.append(page)
        for page in self._pages[:count]:
            if not page.url.startswith(self.url.rstrip("/")):
                await page.goto(self.url, wait_until="domcontentloaded", timeout=30000)
        return self._pages[:count]

    async def submit_on_page(self, page: Page, code: str, account: str) -> str:
        try:
            if not page.url.startswith(self.url.rstrip("/")):
                await page.goto(self.url, wait_until="domcontentloaded", timeout=30000)

            ok_btn = page.locator("button:has-text('OK'), .swal2-confirm").first
            if await ok_btn.is_visible():
                await ok_btn.click()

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

            notice_text = await self._wait_for_result_text(page, timeout_sec=8.0)
            return notice_text or "Không bắt được nội dung thông báo trên trang (hết thời gian chờ)."
        except Exception as exc:
            logger.exception("Lỗi khi nhập code=%s cho tk=%s", code, account)
            return f"Lỗi thao tác trình duyệt: {exc}"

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
                await self._browser.close()
                self._browser = None
            if self._playwright:
                await self._playwright.stop()
                self._playwright = None


# ==============================================================================
# ĐIỀU PHỐI BOT CHÍNH + TELETHON USERBOT
# ==============================================================================
class AutomationCoordinator:
    def __init__(self, bot_app: Application):
        self.bot_app = bot_app
        self.web_pool = CodeWebPool(TARGET_URL, num_tabs=NUM_TABS, headless=HEADLESS_BROWSER)
        self.tele_client: Optional[TelegramClient] = None
        self.login_state: Dict[str, object] = {}
        self.scan_lock = asyncio.Lock()

    async def notify_admin(self, text: str) -> None:
        try:
            await self.bot_app.bot.send_message(chat_id=ADMIN_ID, text=text)
        except Exception as exc:
            logger.error("Không gửi được tin nhắn về admin: %s", exc)

    async def start_userbot_if_ready(self) -> Tuple[bool, str]:
        cfg = await store.get_tele_config()
        if not cfg:
            return False, "Chưa cấu hình API Telegram (api_id / api_hash) trong DB."

        api_id, api_hash, session_str = cfg
        if self.tele_client and self.tele_client.is_connected():
            if await self.tele_client.is_user_authorized():
                return True, "Userbot Telegram đã sẵn sàng."

        client = TelegramClient(StringSession(session_str), api_id, api_hash)
        await client.connect()

        if not await client.is_user_authorized():
            self.tele_client = client
            return False, "Cần đăng nhập số điện thoại + OTP cho nick Telegram."

        new_session = client.session.save()
        if new_session and new_session != session_str:
            await store.save_session_string(new_session)

        self.tele_client = client
        self._attach_group_listener(client)
        asyncio.create_task(self.web_pool.start())
        return True, f"Đã kết nối nick Telegram từ DB và theo dõi nhóm: {TARGET_GROUP}"

    def _attach_group_listener(self, client: TelegramClient) -> None:
        client.remove_event_handler(self._on_new_group_message)
        client.add_event_handler(
            self._on_new_group_message, events.NewMessage(chats=TARGET_GROUP)
        )

    def _detect_media_kind(self, msg) -> Optional[str]:
        if getattr(msg, "photo", None):
            return "image"
        if getattr(msg, "video", None):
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
        msg = event.message
        if not msg:
            return

        kind = self._detect_media_kind(msg)
        if not kind:
            return

        async with self.scan_lock:
            start_ts = time.monotonic()
            label_vi = "hình ảnh" if kind == "image" else "video"
            await self.notify_admin(
                f"📥 Phát hiện {label_vi} mới trên nhóm {TARGET_GROUP}. Đang tải và quét code..."
            )

            with tempfile.TemporaryDirectory() as tmpdir:
                ext = ".jpg" if kind == "image" else ".mp4"
                media_path = await msg.download_media(
                    file=os.path.join(tmpdir, f"media{ext}")
                )
                if not media_path or not os.path.exists(media_path):
                    await self.notify_admin(f"⚠️ Không tải được {label_vi} từ nhóm Telegram.")
                    return

                if kind == "image":
                    codes, raw_lines = await asyncio.to_thread(
                        extract_codes_from_image, media_path
                    )
                else:
                    codes, raw_lines = await asyncio.to_thread(
                        extract_codes_from_video, media_path
                    )

            elapsed = time.monotonic() - start_ts
            if not codes:
                sample_raw = ", ".join(raw_lines[:10]) if raw_lines else "Không đọc được chữ"
                await self.notify_admin(
                    f"❌ Quét {label_vi} xong sau {elapsed:.2f}s nhưng không lọc ra code hợp lệ.\n"
                    f"• Chữ OCR thô: {sample_raw}"
                )
                return

            code_list_str = "\n".join(f"• {c}" for c in codes)
            await self.notify_admin(
                f"✅ Phát hiện {len(codes)} code từ {label_vi} sau {elapsed:.2f}s:\n{code_list_str}\n\n"
                f"Đang chuẩn bị tab và nhập code lên {TARGET_URL}..."
            )

            accounts = await store.load_accounts()
            if not accounts:
                await self.notify_admin(
                    "⚠️ Chưa có tài khoản nào được đăng ký chờ nhập code trong DB. "
                    "Hãy bấm 'Đăng ký TK nhập code' rồi gửi danh sách tài khoản (mỗi dòng 1 TK)."
                )
                return

            pair_count = min(len(codes), len(accounts), max(NUM_TABS, len(codes)))
            pages = await self.web_pool.ensure_ready_pages(pair_count)

            tasks = []
            for idx in range(pair_count):
                code = codes[idx]
                acc = accounts[idx]
                page = pages[idx]
                tasks.append(self._process_single_pair(page, code, acc, idx + 1))

            await asyncio.gather(*tasks)

    async def _process_single_pair(
        self, page: Page, code: str, account: str, tab_no: int
    ) -> None:
        note = await self.web_pool.submit_on_page(page, code, account)
        await store.insert_scan_log(account, code, note)
        report = (
            f"📌 Kết quả [Tab {tab_no}]\n"
            f"• Tài khoản: {account}\n"
            f"• Mã code: {code}\n"
            f"• Ghi chú web: {note}"
        )
        await self.notify_admin(report)


# ==============================================================================
# GIAO DIỆN LỆNH & NÚT BẤM TRÊN BOT CHÍNH
# ==============================================================================
def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔐 Đăng ký / Đổi API & Nick Tele", callback_data="setup_tele"
                ),
                InlineKeyboardButton(
                    "➕ Đăng ký thêm TK nhập code", callback_data="reg_accounts"
                ),
            ],
            [
                InlineKeyboardButton("📋 Xem danh sách TK", callback_data="list_accounts"),
                InlineKeyboardButton("🗑️ Xóa toàn bộ TK", callback_data="clear_accounts"),
            ],
            [
                InlineKeyboardButton("🌐 Mở sẵn 6 tab web", callback_data="open_tabs"),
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
        f"🤖 **BOT QUÉT VIDEO & HÌNH ẢNH TỰ ĐỘNG**\n"
        f"• Lưu trữ dữ liệu: {db_mode}\n"
        f"• Nhóm theo dõi: {TARGET_GROUP}\n"
        f"• Trang nhập code: {TARGET_URL}\n"
        f"• Trạng thái Tele: {status_msg} ({'OK' if ok else 'Chưa xong'})\n"
        f"• Số TK chờ nhập code: {len(accs)}\n\n"
        f"Chọn chức năng bên dưới:"
    )
    await update.message.reply_text(
        text, reply_markup=main_menu_keyboard(), parse_mode="Markdown"
    )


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
                f"Hiện đang có {existing_count} tài khoản đã lưu.\n"
                "Gửi thêm danh sách tài khoản mới để nối tiếp vào danh sách (mỗi dòng 1 tài khoản, "
                "không làm mất các tài khoản đã đăng ký trước đó):"
            )

        elif data == "list_accounts":
            accs = await store.load_accounts()
            if not accs:
                await query.message.reply_text("Chưa có tài khoản nào được đăng ký.")
            else:
                body = "\n".join(f"{i + 1}. {a}" for i, a in enumerate(accs))
                await query.message.reply_text(
                    f"📋 Danh sách TK chờ nhập code ({len(accs)}):\n{body}"
                )

        elif data == "clear_accounts":
            await store.clear_accounts()
            await query.message.reply_text(
                "🗑️ Đã xóa toàn bộ danh sách tài khoản chờ nhập code.",
                reply_markup=main_menu_keyboard(),
            )

        elif data == "open_tabs":
            await query.message.reply_text(f"Đang mở sẵn {NUM_TABS} tab tới {TARGET_URL}...")
            await coord.web_pool.ensure_ready_pages(NUM_TABS)
            await query.message.reply_text(f"✅ Đã mở sẵn {NUM_TABS} tab.")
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
            f"✅ Đã thêm {len(added)} tài khoản mới (tổng hiện có: {len(all_accs)} TK):\n{added_str}",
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
        await update.message.reply_text(
            "📩 Đã gửi mã OTP tới Telegram/SMS. Hãy nhập mã OTP (ví dụ 12345):"
        )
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
            await update.message.reply_text(
                f"❌ Đăng nhập OTP thất bại: {exc}\nVui lòng nhập lại OTP:"
            )
            return

        session_str = client.session.save()
        if session_str:
            await store.save_session_string(session_str)

        coord.login_state.clear()
        coord._attach_group_listener(client)
        asyncio.create_task(coord.web_pool.start())
        await update.message.reply_text(
            f"✅ Đăng nhập & lưu session vào PostgreSQL thành công! Đang theo dõi {TARGET_GROUP}.",
            reply_markup=main_menu_keyboard(),
        )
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

        session_str = client.session.save()
        if session_str:
            await store.save_session_string(session_str)

        coord.login_state.clear()
        coord._attach_group_listener(client)
        asyncio.create_task(coord.web_pool.start())
        await update.message.reply_text(
            f"✅ Xác thực 2FA & lưu session vào PostgreSQL thành công! Đang theo dõi {TARGET_GROUP}.",
            reply_markup=main_menu_keyboard(),
        )
        return


async def post_init(app: Application) -> None:
    await store.init_db()
    coord = AutomationCoordinator(app)
    app.bot_data["coord"] = coord
    ok, msg = await coord.start_userbot_if_ready()
    await coord.notify_admin(f"🚀 Bot đã khởi động.\n• Trạng thái: {msg} (Ready={ok})")


async def post_shutdown(app: Application) -> None:
    coord: Optional[AutomationCoordinator] = app.bot_data.get("coord")
    if coord:
        await coord.web_pool.close()
        if coord.tele_client:
            await coord.tele_client.disconnect()


def main() -> None:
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
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
