# invoice_job.py
"""
Job tự động lấy hóa đơn: XML từ GDT → parse → NCC; rồi PDF bản gốc từ site tra cứu.
Có hộp chờ: lỗi → hẹn lượt sau; HĐ đã xử lý → không lấy lại.

Lệnh:
    python web/invoice_job.py init-db
    python web/invoice_job.py add-company --mst 1201496252 --username 1201496252-U002 [--name ...]
    python web/invoice_job.py tick                 # Task Scheduler gọi 2–3 lần/ngày = xml + mail + pdf
    python web/invoice_job.py xml [--company MST] [--limit N]   # B1: chỉ GDT (danh sách + XML)
    python web/invoice_job.py pdf [--company MST] [--limit N]   # B2: chỉ PDF từ site NCC, không gọi GDT
    python web/invoice_job.py mail [--days 7] [--limit N]       # chỉ đọc mail hóa đơn (IMAP, chỉ đọc)
    python web/invoice_job.py sweep [--month 2026-09]
    # Mô hình hàng đợi (thay cho tick): sync-lists sinh việc, worker làm việc liên tục
    python web/invoice_job.py sync-lists [--company MST]        # 3 lần/ngày: danh sách → hộp chờ XML
    python web/invoice_job.py worker --type xml|pdf [--once]    # chạy mãi, xoay vòng qua các công ty
    python web/invoice_job.py status
    python web/invoice_job.py requeue --status dead|no_source [--type xml|pdf] [--mst-tcgp X]
    python web/invoice_job.py set-provider --mst-tcgp X --source-id Y [--name ...]

Cấu hình (biến môi trường hoặc file .env ở thư mục gốc project):
    DATABASE_URL          postgresql://user:pass@host:5432/dbname
    HDT_PASSWORD_<MST>    mật khẩu GDT của công ty CHƯA có trên WeInvoice, vd HDT_PASSWORD_1201496252.
                          MST đã kết nối trên WeInvoice dùng mật khẩu lưu (mã hoá) trong DB, xét trước.
                          Không còn HDT_PASSWORD chung: nó từng bị gửi cho mọi MST thiếu khóa riêng
                          và làm Thuế khóa tài khoản (11/11/2026).
    INVOICE_OUTPUT_DIR    mặc định <root>/output
    INVOICE_TYPES         mặc định "mua-all,ban-all"
    INVOICE_SAVE_ZIP      mặc định 1: lưu ZIP gốc từ GDT vào <output>/temp/ (cùng cấu trúc xml/)
    INVOICE_LIST_SOURCE   excel (mặc định): danh sách lấy bằng nút "Xuất Excel" của cổng, 1 request
                          mỗi loại HĐ, file gốc lưu ở <output>/list/; lỗi thì lượt sau lấy lại, không
                          lùi JSON | json: API danh sách phân trang (không áp dụng cho HĐ MTT)
    INVOICE_MAIL_USER/HOST/PORT/FOLDER/DAYS   hộp mail hóa đơn (IMAP SSL; không có USER → bỏ bước mail)
    INVOICE_MAIL_AUTH     password (mặc định) | oauth2_microsoft | oauth2_google — xem .env.example

Một lượt `tick`, cho từng công ty:
    1. Token: dùng JWT còn hạn trong DB; hết hạn / bị 401 mới đăng nhập (giải captcha).
    2. Lấy NGUYÊN danh sách 30 ngày gần nhất (+ lấp khoảng trống nếu job nghỉ lâu) cho mọi loại HĐ
       trước, rồi mới tải XML. HĐ đã có → bỏ qua. HĐ mới → vào hộp chờ (task XML).
    3. Hàng đợi XML (cũ trước, nên HĐ lỗi lượt trước được xử lý trước HĐ mới).
    4. Mail hóa đơn (nếu cấu hình): XML cho HĐ Thuế không có XML, PDF đính kèm, link tra cứu.
    5. Hàng đợi PDF (không cần GDT, vẫn chạy khi đăng nhập GDT lỗi).
    GDT lỗi tạm thời 5 lần liên tiếp → dừng phần GDT, phần còn lại chờ lượt sau.
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import requests                                   # noqa: E402
from dotenv import load_dotenv                    # noqa: E402

load_dotenv(ROOT / ".env")

import api_client                                 # noqa: E402
import gdt_detail                                 # noqa: E402
import gdt_detail_view                            # noqa: E402
import gdt_login_guard                            # noqa: E402
import gdt_pdf                                    # noqa: E402
import job_policy                                 # noqa: E402
import mail_ingest                                # noqa: E402
import mail_reader                                # noqa: E402
import pdf_providers                              # noqa: E402
import weinvoice_bridge                           # noqa: E402
import xml_parser                                 # noqa: E402
from api_client import GDTAuthError, GDTError     # noqa: E402
from invoice_store import InvoiceStore, is_connection_error  # noqa: E402
from pdf_providers import PdfFetchError           # noqa: E402

log = logging.getLogger("invoice_job")

VN_TZ = timezone(timedelta(hours=7))
XML_THROTTLE_SECONDS = 0.7      # nhịp gọi GDT, giữ như app tham khảo
RATE_LIMIT_PAUSE_SECONDS = 60   # GDT trả 429 khi tải XML: nghỉ 60, 120, 240, 300 s rồi mới ngắt mạch
RATE_LIMIT_PAUSE_MAX = 300
CLAIM_BATCH = 50
DEFAULT_XML_LIMIT = 300         # mỗi công ty mỗi lượt
DEFAULT_PDF_LIMIT = 50


class LoginError(Exception):
    """Không đăng nhập được GDT → dừng phần GDT của công ty trong lượt này."""


class TaskError(Exception):
    def __init__(self, msg: str, kind: str):
        super().__init__(msg)
        self.kind = kind


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------

def today_vn():
    return datetime.now(VN_TZ).date()


def output_dir() -> Path:
    return Path(os.getenv("INVOICE_OUTPUT_DIR") or ROOT / "output")


def save_zip_enabled() -> bool:
    """Lưu ZIP gốc từ GDT vào <out>/temp/ (mặc định bật; INVOICE_SAVE_ZIP=0 để tắt)."""
    return os.getenv("INVOICE_SAVE_ZIP", "1").strip().lower() not in ("0", "false", "no", "off")


def atomic_write(path: Path, data: bytes) -> None:
    """Ghi .tmp rồi đổi tên: job bị ngắt giữa chừng không để lại file dở."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def invoice_path(out_dir: Path, kind_dir: str, task: dict, company_mst: str, ext: str) -> Path:
    """<out>/<xml|pdf>/<MST công ty>/<năm>/<tháng>/<MST người bán>/{khmshdon}_{khhdon}_{shdon}.<ext>"""
    inv = {
        "tdlap": task["ngay_lap"].isoformat() if task.get("ngay_lap") else "",
        "nbmst": task["nbmst"], "khmshdon": task["khmshdon"],
        "khhdon": task["khhdon"], "shdon": task["shdon"],
    }
    return (out_dir / kind_dir / api_client.invoice_rel_dir(inv, company_mst)
            / api_client.invoice_filename(inv, ext))


def classify(exc: Exception) -> str:
    """Exception → error_kind cho hộp chờ / ngắt sớm."""
    if isinstance(exc, (GDTError, PdfFetchError, TaskError)):
        return exc.kind
    if isinstance(exc, requests.RequestException):
        return "network"
    msg = str(exc)
    if "429" in msg:
        return "rate_limit"
    if "không phản hồi" in msg:
        return "network"
    if isinstance(exc, RuntimeError):     # lỗi API GDT khác từ api_client
        return "server"
    return "other"


def gdt_password(company: dict) -> str:
    """Mật khẩu trong .env của đúng MST này (HDT_PASSWORD_<MST>). Không lùi về khóa chung."""
    key = "HDT_PASSWORD_" + re.sub(r"[^0-9A-Za-z]", "_", company["company_mst"])
    return os.getenv(key, "")


def resolve_password(store, company: dict) -> tuple[str, str]:
    """(mật khẩu, nguồn). Thứ tự: WeInvoice (DB, mã hoá) → HDT_PASSWORD_<MST> (.env).

    DB đứng trước: user đổi mật khẩu trên WeInvoice thì phải có hiệu lực ngay, không bị
    một dòng .env cũ đè. Không có ở đâu → LoginError, KHÔNG thử mật khẩu nào khác.
    Dòng WeInvoice của tài khoản đang ERROR / EXPIRED (Thuế từ chối) → LoginError, không lùi về .env.
    """
    mst, username = company["company_mst"], company["gdt_username"]
    try:
        password = weinvoice_bridge.password_for(store, mst, username)
    except ValueError as exc:     # có mật khẩu WeInvoice nhưng giải mã không được (sai khoá)
        raise LoginError(f"Không đăng nhập: {exc}") from exc
    if password:
        return password, "weinvoice"
    # Đã kết nối được trên WeInvoice rồi Thuế từ chối (ERROR / EXPIRED) → chờ khách cập nhật mật khẩu,
    # KHÔNG tự thử mật khẩu .env (09/12)
    rejected = weinvoice_bridge.rejected_connection(store, mst, username)
    if rejected:
        raise LoginError(f"Cục Thuế đã từ chối mật khẩu của MST {mst} ({rejected.get('conn_msg') or rejected['conn_stts']}). "
                         f"Đã dừng lấy dữ liệu: chờ cập nhật mật khẩu ở màn Kết nối Cục Thuế của WeInvoice")
    password = gdt_password(company)
    if password:
        return password, "env"
    try:
        removed = weinvoice_bridge.removed_from_weinvoice(store, mst)
    except Exception:  # noqa: BLE001 — chỉ để chọn câu báo
        removed = False
    if removed:
        raise LoginError(f"MST {mst} đã bị xoá khỏi WeInvoice (không còn mật khẩu Thuế) — "
                         f"thêm lại MST trên WeInvoice để tiếp tục lấy hoá đơn")
    raise LoginError(f"Thiếu mật khẩu: MST {mst} chưa có mật khẩu Thuế trên WeInvoice "
                     f"(màn Kết nối Cục Thuế)")


# ---------------------------------------------------------------------------
# Token: dùng lại JWT còn hạn, hạn chế đăng nhập (= giải captcha)
# ---------------------------------------------------------------------------

class TokenProvider:
    MAX_LOGINS_PER_RUN = 2
    FALLBACK_TTL = timedelta(minutes=30)   # khi token không có claim exp

    def __init__(self, store: InvoiceStore, company: dict, stats: Counter):
        self.store = store
        self.company = company
        self.stats = stats
        self.logins = 0
        self._token = None

    @property
    def mst(self) -> str:
        return self.company["company_mst"]

    def get(self) -> str:
        if self._token is None:
            self._token = self.store.get_token(self.mst)
            if self._token:
                self.stats["token_reused"] += 1
            else:
                self._token = self._login_locked(rejected=None)
        return self._token

    def refresh(self) -> str:
        """GDT từ chối token (401/403) → bỏ token, đăng nhập lại."""
        self._token = self._login_locked(rejected=self._token)
        return self._token

    def _login_locked(self, rejected: str | None) -> str:
        """Đăng nhập dưới khóa theo công ty.

        Có khóa rồi thì đọc lại token trong DB trước: worker khác vừa đăng nhập xong
        (token mới, khác cái bị từ chối) thì dùng luôn, không giải captcha lần nữa.
        """
        with self.store.login_lock(self.mst):
            current = self.store.get_token(self.mst)
            if current and current != rejected:
                self.stats["token_reused"] += 1
                return current
            if rejected:
                self.store.invalidate_token(self.mst)
            return self._login()

    def _login(self) -> str:
        if self.logins >= self.MAX_LOGINS_PER_RUN:
            raise LoginError(f"Đã đăng nhập {self.logins} lần trong lượt này, dừng để tránh lặp captcha")
        username = self.company["gdt_username"]
        # Tài khoản đã bị Thuế từ chối (sai mật khẩu / bị khoá) → khoá cả tài khoản, với MỌI mật khẩu, tới khi
        # khách kết nối lại thành công trên WeInvoice (login-test xoá chặn) hoặc unblock-login (09/12).
        # Thuế khóa tài khoản sau 5 lần sai, nên job không bao giờ tự thử mật khẩu khác.
        blocked = gdt_login_guard.account_block(self.store, username)
        if blocked and self._reconnected_since(blocked):
            gdt_login_guard.clear(self.store, username)
            log.info("[%s] khách đã kết nối lại thành công trên WeInvoice sau lúc bị chặn → bỏ chặn", self.mst)
            blocked = None
        if blocked:
            self.stats["login_blocked"] += 1
            raise LoginError(gdt_login_guard.describe(blocked))
        password, source = resolve_password(self.store, self.company)
        self.logins += 1
        self.stats["logins"] += 1
        res = api_client.authenticate_auto(username, password)
        if not res["ok"]:
            reason = res.get("reason")
            if reason in gdt_login_guard.REASONS:
                if source == "weinvoice" and self._reconnected_meanwhile(password):
                    log.warning("[%s] Thuế từ chối mật khẩu cũ, nhưng khách vừa kết nối lại bằng mật khẩu mới "
                                "→ không khoá", self.mst)
                else:
                    gdt_login_guard.record(self.store, username, self.mst, reason, res["message"], password)
                    # Màn Kết nối Cục Thuế báo lỗi (chỉ dòng CONNECTED của đúng tài khoản; MST chỉ dùng .env: 0 dòng)
                    weinvoice_bridge.mark_login_failed(self.store, self.mst, username, res["message"])
            raise LoginError(f"Đăng nhập GDT thất bại sau {res['attempts']} lần: {res['message']}")
        gdt_login_guard.clear(self.store, username)
        token = res["token"]
        expires = api_client.jwt_expiry(token) or datetime.now(timezone.utc) + self.FALLBACK_TTL
        self.store.save_token(self.mst, token, expires)
        log.info("[%s] đăng nhập OK (captcha %d lần), token hết hạn %s",
                 self.mst, res["attempts"], expires.astimezone(VN_TZ).strftime("%d/%m %H:%M"))
        return token

    def _reconnected_since(self, blocked: dict) -> bool:
        """Khách đã nhập mật khẩu ở form WeInvoice và Thuế nhận SAU lần bị từ chối gần nhất (dòng CONNECTED,
        `conn_chk_dtm` ≥ `blocked_at`) → được chạy tiếp, kể cả khi login-test không xoá được chặn."""
        try:
            return bool(weinvoice_bridge.connected_since(self.store, self.mst, self.company["gdt_username"],
                                                         blocked.get("blocked_at")))
        except Exception:  # noqa: BLE001 — không chắc thì giữ chặn
            log.exception("[%s] không kiểm được kết nối lại trên WeInvoice", self.mst)
            return False

    def _reconnected_meanwhile(self, tried: str) -> bool:
        """Trong lúc đang đăng nhập (vài giây giải captcha), khách đã cập nhật mật khẩu mới trên WeInvoice và
        đăng nhập thử thành công → mật khẩu cũ bị từ chối không được khoá lại tài khoản vừa kết nối."""
        try:
            current = weinvoice_bridge.password_for(self.store, self.mst, self.company["gdt_username"])
        except Exception:  # noqa: BLE001 — không chắc thì khoá (an toàn cho tài khoản)
            return False
        return bool(current) and current != tried


def call_gdt(tokens: TokenProvider, fn):
    """Gọi fn(token). Token bị từ chối → đăng nhập lại 1 lần rồi gọi lại."""
    try:
        return fn(tokens.get())
    except GDTAuthError:
        log.info("[%s] GDT từ chối token → đăng nhập lại", tokens.mst)
        return fn(tokens.refresh())


# ---------------------------------------------------------------------------
# Bước 1: đồng bộ danh sách
# ---------------------------------------------------------------------------

def list_source() -> str:
    """Nguồn danh sách HĐ: 'excel' (mặc định) | 'json' (INVOICE_LIST_SOURCE)."""
    return "json" if os.getenv("INVOICE_LIST_SOURCE", "").strip().lower() == "json" else "excel"


def list_path(out_dir: Path, company_mst: str, sub_type: str, start, end) -> Path:
    """<out>/list/<MST công ty>/<sub_type>_<từ ngày>_<đến ngày>.xlsx — file gốc GDT xuất."""
    return out_dir / "list" / company_mst / f"{sub_type}_{start:%Y%m%d}_{end:%Y%m%d}.xlsx"


def fetch_list(tokens, company_mst: str, sub_type: str, start, end, stats) -> list:
    """
    Danh sách HĐ 1 sub-type trong 1 khoảng ngày (≤ 30 ngày) bằng file Excel như nút "Xuất Excel"
    của cổng (1 request), lưu file gốc vào <out>/list/ rồi mới đọc.

    KHÔNG lùi về API JSON khi Excel lỗi (09/11, theo user): JSON phân trang 50 HĐ/trang, không theo
    nổi khối lượng thật, và HĐ MTT còn cần 1 captcha mỗi trang (0318793907 tháng 10/2026: 62.943 HĐ
    bán MTT ≈ 1.259 captcha). Excel lỗi → ném lỗi, sync_lists dừng sub-type đó, mốc đồng bộ không
    dời → lượt sau lấy lại khoảng đó. Chỉ dùng JSON khi đặt hẳn INVOICE_LIST_SOURCE=json (trừ MTT).
    """
    if list_source() == "json" and not sub_type.endswith("-mtt"):
        return call_gdt(tokens, lambda tok: api_client.fetch_invoices_subtype(
            tok, sub_type, start.isoformat(), end.isoformat()))
    data = call_gdt(tokens, lambda tok: api_client.export_invoice_list(
        tok, sub_type, start.isoformat(), end.isoformat()))
    try:
        atomic_write(list_path(output_dir(), company_mst, sub_type, start, end), data)
    except OSError as e:                 # file đang mở trong Excel... → không chặn việc lấy danh sách
        log.warning("[%s] không lưu được file danh sách %s: %s", company_mst, sub_type, e)
    return api_client.parse_invoice_list_excel(data, sub_type)   # sai mẫu → GDTError bad_content, file gốc vẫn giữ


def sync_lists(store, company, tokens, sub_types, windows_for, breaker, stats,
               move_cursor: bool = True) -> None:
    mst = company["company_mst"]
    for st in sub_types:
        last_ok = None
        for start, end in windows_for(st):
            if breaker.open:
                return
            try:
                rows = fetch_list(tokens, mst, st, start, end, stats)
            except LoginError:
                raise
            except Exception as e:  # noqa: BLE001
                kind = classify(e)
                breaker.record(False, kind)
                stats["sync_errors"] += 1
                log.warning("[%s] lỗi lấy danh sách %s %s→%s (%s): %s",
                            mst, st, start, end, kind, e)
                break       # đoạn sau phụ thuộc đoạn trước (mốc đồng bộ) → dừng sub-type này
            breaker.record(True)
            normalized = [n for n in (job_policy.normalize_list_row(r, mst, st) for r in rows) if n]
            if len(normalized) < len(rows):
                log.warning("[%s] bỏ %d dòng thiếu nbmst/khhdon/shdon", mst, len(rows) - len(normalized))
            # Danh sách GDT mỗi lần một khác (nhiều/ít/thiếu/trùng): hộp chờ chỉ nhận HĐ chưa có trong DB
            # (upsert_invoices bỏ qua HĐ đã có, kể cả đã xong); HĐ vắng mặt lần này không bị xóa.
            distinct = len({(n["nbmst"], n["khmshdon"], n["khhdon"], n["shdon"]) for n in normalized})
            new = store.upsert_invoices(normalized)
            stats["listed"] += len(rows)
            stats["new_invoices"] += new
            log.info("[%s] %s %s→%s: GDT trả %d HĐ%s → đã có %d (bỏ qua), mới %d (vào hộp chờ)",
                     mst, st, start, end, distinct,
                     f" ({len(normalized) - distinct} dòng trùng)" if len(normalized) > distinct else "",
                     distinct - new, new)
            last_ok = end
        if move_cursor and last_ok:
            store.set_cursor(mst, st, last_ok)


# ---------------------------------------------------------------------------
# Bước 2: hàng đợi XML
# ---------------------------------------------------------------------------

def keep_zip() -> bool:
    """INVOICE_KEEP_ZIP=1: giữ ZIP gốc trong temp/ (mặc định xóa sau khi đã dựng PDF Thuế)."""
    return os.getenv("INVOICE_KEEP_ZIP", "0").strip().lower() not in ("0", "false", "no", "off")


def _zip_no_longer_needed(gdt_pdf_ok: bool) -> bool:
    """ZIP chỉ còn dùng để dựng PDF Thuế (`gdt-pdf`) — dựng xong thì xóa được."""
    if keep_zip():
        return False
    if gdt_pdf.enabled():
        return gdt_pdf_ok          # chưa dựng được → giữ để `gdt-pdf` dựng bù sau
    return True                    # không dùng ZIP nữa


def _do_xml_task(store, company, tokens, task, run_id, out_dir) -> None:
    api_row = {"nbmst": task["nbmst"], "khhdon": task["khhdon"], "shdon": task["shdon"],
               "khmshdon": task["khmshdon"], "_sub_type": task["sub_type"]}
    zip_bytes = call_gdt(tokens, lambda tok: api_client.download_invoice_zip(tok, api_row))
    zip_path = None
    if save_zip_enabled():
        # Lưu ZIP gốc TRƯỚC khi giải nén/parse: XML lỗi vẫn còn bản gốc để đối chiếu.
        zip_path = invoice_path(out_dir, "temp", task, company["company_mst"], "zip")
        atomic_write(zip_path, zip_bytes)
    try:
        xml_bytes = xml_parser.extract_xml(zip_bytes)
    except ValueError as e:
        raise TaskError(str(e), "bad_content") from e
    try:
        parsed = xml_parser.parse_xml_bytes(xml_bytes)
    except Exception as e:  # noqa: BLE001
        raise TaskError(f"XML không parse được: {e}", "parse") from e

    if parsed.get("canh_bao"):
        log.warning("[%s] XML %s_%s_%s lệch quy định QĐ 1233: %s", company["company_mst"],
                    task["khmshdon"], task["khhdon"], task["shdon"], "; ".join(parsed["canh_bao"]))

    path = invoice_path(out_dir, "xml", task, company["company_mst"], "xml")
    atomic_write(path, xml_bytes)
    partner = parsed.get("nguoi_ban") if task["direction"] == "mua" else parsed.get("nguoi_mua")
    store.complete_xml(task, run_id, path.relative_to(out_dir).as_posix(),
                       hashlib.sha256(xml_bytes).hexdigest(), parsed, partner)
    _log_xml(company["company_mst"], task, parsed, path.relative_to(out_dir).as_posix())
    gdt_pdf_ok = False
    if gdt_pdf.enabled():
        gdt_pdf_ok = save_gdt_pdf(store, task, company["company_mst"], zip_bytes, out_dir) is not None
    # ZIP nặng nhất trong output/ (chứa cả HTML + ảnh): dựng xong PDF Thuế thì xóa
    if zip_path is not None and _zip_no_longer_needed(gdt_pdf_ok):
        try:
            zip_path.unlink()
        except OSError as e:                    # file đang bị giữ → để lượt sau / clean-temp dọn
            log.info("[%s] Không xóa được ZIP %s: %s", company["company_mst"], zip_path, e)


def save_gdt_pdf(store, task: dict, company_mst: str, zip_bytes: bytes, out_dir: Path) -> str | None:
    """PDF "bản của Thuế" từ invoice.html trong ZIP → <out>/pdf_gdt/… + invoice_xml.gdt_pdf_path.
    Bản tạm khi chưa có PDF gốc NCC. Lỗi chỉ ghi log, không làm hỏng task XML."""
    try:
        pdf = gdt_pdf.render(zip_bytes)
    except gdt_pdf.GdtPdfError as e:
        log.warning("[%s] Không dựng được PDF của Thuế cho %s: %s", company_mst, _label(task), e)
        return None
    path = invoice_path(out_dir, "pdf_gdt", task, company_mst, "pdf")
    atomic_write(path, pdf)
    rel = path.relative_to(out_dir).as_posix()
    store.set_gdt_pdf(task["id"], rel)
    return rel


def _label(task: dict) -> str:
    return f"{task['khmshdon']}_{task['khhdon']}_{task['shdon']}"


def _money(v) -> str:
    try:
        return f"{float(v):,.0f}"
    except (TypeError, ValueError):
        return "-"


def _log_xml(mst: str, task: dict, parsed: dict, path_rel: str) -> None:
    """1 dòng log / HĐ để đối chiếu: người bán, ngày, tổng tiền, số dòng hàng, NCC HĐĐT, mã tra cứu."""
    tc = parsed.get("thong_tin_chung") or {}
    nb = parsed.get("nguoi_ban") or {}
    xml_total = (parsed.get("thanh_toan") or {}).get("tong_tien_tt")
    log.info("[%s] XML OK %s | bán %s %s | ngày %s | tổng %s | %d dòng hàng | MSTTCGP %s | mã tra cứu %s | %s",
             mst, _label(task), nb.get("mst") or task["nbmst"], (nb.get("ten") or "")[:40],
             tc.get("ngay_lap") or task.get("ngay_lap"), _money(xml_total), len(parsed.get("hang_hoa") or []),
             tc.get("mst_tcgp") or "-", parsed.get("ma_tra_cuu") or "-", path_rel)
    try:                                    # danh sách GDT và XML phải khớp tổng tiền
        if task.get("tong_tien") is not None and xml_total is not None \
                and abs(float(task["tong_tien"]) - float(xml_total)) >= 1:
            log.warning("[%s] XML %s lệch tổng tiền: danh sách GDT %s, XML %s", mst, _label(task),
                        _money(task["tong_tien"]), _money(xml_total))
    except (TypeError, ValueError):
        pass


def log_box(store) -> None:
    """Cuối lượt: hộp chờ còn bao nhiêu việc, theo loại / trạng thái."""
    counts = store.status_report()["counts"]
    for tt in ("xml", "pdf"):
        parts = [f"{r['status']} {r['n']}" for r in counts if r["task_type"] == tt]
        log.info("Hộp chờ %s: %s", tt.upper(), ", ".join(parts) or "trống")


def _no_xml_on_gdt(task: dict, kind: str) -> bool:
    """
    HĐ lấy từ danh sách Excel (không có hthdon): HĐ không mã (ký hiệu 'K...') mà GDT trả 500 khi tải
    XML = HĐ gửi Thuế theo bảng tổng hợp. Dữ liệu thật 10/2026: 19/19 HĐ hthdon=2 trả 500, 30/30 HĐ
    không mã hthdon=0 tải được → cho nằm chờ như hthdon=2, không thử lại suốt 10 ngày.
    """
    return (kind == "not_ready" and task.get("hthdon") is None
            and str(task.get("khhdon") or "").upper().startswith("K"))


# Lỗi tải XML mà Thuế không bao giờ có XML nữa / đã thử hết lượt → dùng chi tiết GDT làm cách cuối cùng
LAST_RESORT_KINDS = frozenset({"not_ready", "no_record"})


def _detail_fetched(task: dict) -> bool:
    raw = task.get("list_raw") or {}
    return isinstance(raw, dict) and bool(raw.get("_gdt_detail_at"))


def last_resort_gdt_copy(store, tokens, task: dict, out_dir: Path) -> None:
    """
    CÁCH CUỐI CÙNG khi chắc chắn không lấy được XML từ Thuế (Thuế báo "Không tồn tại hồ sơ gốc", hoặc
    500 hết 10 lần thử → `dead`): chi tiết GDT (nếu chưa xem) + PDF Thuế dựng từ đó. Mail / tải lên / NCC
    về sau vẫn thay thế. Lỗi chỉ ghi log.
    """
    if _detail_fetched(task):
        save_detail_pdf(store, task, out_dir)
    else:
        fetch_gdt_detail(store, tokens, task, out_dir=out_dir, last_resort=True)


def save_detail_pdf(store, task: dict, out_dir: Path) -> str | None:
    """PDF "bản của Thuế" dựng từ chi tiết GDT đã lưu trong DB → <out>/pdf_gdt/… + invoices.gdt_pdf_path.
    HĐ đã có XML → None (bản từ ZIP / PDF gốc lo). Lỗi chỉ ghi log."""
    if not gdt_pdf.enabled():
        return None
    data = store.detail_view_data(task["id"])
    if data is None:
        return None
    inv, lines = data
    try:
        pdf = gdt_pdf.render_html(gdt_detail_view.build_html(inv, lines), gdt_detail_view.BG_FILE)
    except gdt_pdf.GdtPdfError as e:
        log.warning("[%s] Không dựng được PDF Thuế (từ chi tiết GDT) cho %s: %s",
                    task.get("company_mst"), _label(task), e)
        return None
    path = invoice_path(out_dir, "pdf_gdt", task, task["company_mst"], "pdf")
    atomic_write(path, pdf)
    rel = path.relative_to(out_dir).as_posix()
    store.set_detail_pdf(task["id"], rel)
    return rel


def gdt_detail_enabled() -> bool:
    """INVOICE_GDT_DETAIL=0 tắt việc xem chi tiết HĐ trên GDT khi Thuế không có XML (mặc định bật)."""
    return os.getenv("INVOICE_GDT_DETAIL", "1").strip().lower() not in ("0", "false", "no", "off")


def fetch_gdt_detail(store, tokens, task: dict, raise_errors: bool = False,
                     out_dir: Path | None = None, last_resort: bool = False) -> dict | None:
    """
    HĐ Thuế không có XML → API "Xem hóa đơn" của GDT → lưu phần đầu + dòng hàng (nguon='gdt_detail').
    Trả JSON GDT (để biết hthdon) hoặc None khi không gọi / không lấy được. Lỗi chỉ ghi log: đây là
    nguồn dự phòng, không được làm hỏng task XML (`raise_errors`: lệnh `gdt-detail` tự đếm lỗi GDT).
    Chưa làm cho HĐ máy tính tiền (sco-query cần captcha).
    PDF Thuế (cần `out_dir`) chỉ dựng khi hết cách lấy XML: HĐ gửi theo bảng tổng hợp (Thuế không bao giờ có
    XML từng HĐ) hoặc `last_resort` (không tồn tại hồ sơ gốc / hết lượt thử XML). HĐ thường còn chờ XML thì
    chỉ lưu dòng hàng.
    """
    mst = tokens.mst
    if not gdt_detail_enabled() or str(task.get("sub_type") or "").endswith("-mtt"):
        return None
    try:
        js = call_gdt(tokens, lambda tok: api_client.fetch_invoice_detail_json(
            tok, task["nbmst"], task["khhdon"], int(task["shdon"]), int(task["khmshdon"] or 1)))
    except LoginError as e:
        if raise_errors:
            raise
        log.warning("[%s] Chi tiết GDT %s: không đăng nhập được (%s)", mst, _label(task), e)
        return None
    except Exception as e:  # noqa: BLE001
        if raise_errors:
            raise
        log.warning("[%s] Chi tiết GDT %s lỗi %s: %s", mst, _label(task), classify(e), e)
        return None
    items = gdt_detail.items(js)
    try:
        saved = store.save_gdt_detail(task["id"], gdt_detail.header(js), items, gdt_detail.hthdon(js))
    except Exception as e:  # noqa: BLE001  (vd DB chưa chạy init-db: CHECK nguon chưa có 'gdt_detail')
        if is_connection_error(e):
            raise
        log.warning("[%s] Không lưu được chi tiết GDT %s: %s", mst, _label(task), e)
        return None
    if saved:
        pdf = (save_detail_pdf(store, task, out_dir)
               if out_dir is not None and (last_resort or gdt_detail.summary_table(js)) else None)
        log.info("[%s] Chi tiết GDT %s: hthdon %s, %d dòng%s, tổng %s%s", mst, _label(task), js.get("hthdon"),
                 len(items), " (tổng theo thuế suất, bảng tổng hợp)" if gdt_detail.summary_table(js) else "",
                 _money(js.get("tgtttbso")), f", PDF Thuế {pdf}" if pdf else "")
    return js


def process_xml(store, company, tokens, breaker, run_id, limit, stats, out_dir) -> None:
    mst = company["company_mst"]
    handled = 0
    while handled < limit and not breaker.open:
        batch = store.claim_tasks("xml", mst, min(CLAIM_BATCH, limit - handled))
        if not batch:
            break
        handled += xml_batch(store, company, tokens, breaker, run_id, batch, stats, out_dir)


def xml_batch(store, company, tokens, breaker, run_id, batch, stats, out_dir,
              release_delay: int = 0) -> int:
    """
    Tải XML cho 1 mẻ task đã nhận (dùng chung cho `tick`/`xml` và worker). Trả về số
    task đã thử. GDT lỗi liên tiếp → phần còn lại trả về hộp chờ (sau `release_delay`
    phút); không đăng nhập được → trả phần còn lại rồi ném LoginError.
    """
    mst = company["company_mst"]
    handled = 0
    for i, task in enumerate(batch):
        if breaker.open:
            store.release_tasks([t["task_id"] for t in batch[i:]], **_delay(release_delay))
            break
        try:
            _do_xml_task(store, company, tokens, task, run_id, out_dir)
            breaker.record(True)
            stats["xml_ok"] += 1
        except LoginError:
            store.release_tasks([t["task_id"] for t in batch[i:]], **_delay(release_delay))
            raise
        except Exception as e:  # noqa: BLE001
            kind = classify(e)
            breaker.record(False, kind)
            if kind == "rate_limit" and not breaker.open:
                # GDT 429: nghỉ tăng dần thay vì gọi tiếp 0,7 s/HĐ — trước đây 5 lần 429 trong 4 giây
                # làm ngắt mạch dừng cả lượt main_auto (26/10/2026, còn 44/47 đoạn chưa chạy)
                wait = min(RATE_LIMIT_PAUSE_SECONDS * 2 ** (breaker.consecutive - 1), RATE_LIMIT_PAUSE_MAX)
                log.warning("[%s] GDT 429 → nghỉ %d s", mst, wait)
                time.sleep(wait)
            # HĐ không mã từ Excel (thiếu hthdon): xem chi tiết để biết có phải bảng tổng hợp không.
            # PDF Thuế chỉ dựng ngay cho bảng tổng hợp; HĐ thường còn chờ XML.
            detail = (fetch_gdt_detail(store, tokens, task, out_dir=out_dir)
                      if _no_xml_on_gdt(task, kind) and not _detail_fetched(task) else None)
            if detail is not None:
                stats["xml_gdt_detail"] += 1
            if detail is not None and not gdt_detail.summary_table(detail) and _no_xml_on_gdt(task, kind):
                # GDT xác nhận HĐ thường (hthdon≠2) → XML chỉ chưa sẵn sàng: thử tải lại theo lịch not_ready
                status = store.fail_task(task, "not_ready", f"XML chưa có trên GDT (500), HĐ hthdon="
                                         f"{detail.get('hthdon')} → đã lưu chi tiết từ GDT, tải lại XML sau", run_id)
                stats["xml_failed"] += 1
                if status == "dead":
                    stats["xml_dead"] += 1
                    save_detail_pdf(store, task, out_dir)    # chi tiết vừa lưu ở trên → chỉ còn dựng PDF
                log.info("[%s] XML %s: Thuế chưa có XML nhưng HĐ không gửi theo bảng tổng hợp → %s, tải lại sau",
                         mst, _label(task), status)
            elif _no_xml_on_gdt(task, kind):
                store.mark_no_source(task, "HĐ không mã, Thuế không có XML (500) → coi như gửi "
                                     "theo bảng tổng hợp; chờ XML/PDF từ mail"
                                     + ("; đã lưu tổng theo thuế suất từ GDT" if detail is not None else ""),
                                     run_id, kind="summary_only")
                stats["xml_summary_only"] += 1
                log.info("[%s] XML %s_%s_%s: HĐ không mã, Thuế không có XML → chờ nguồn khác",
                         mst, task["khmshdon"], task["khhdon"], task["shdon"])
            else:
                status = store.fail_task(task, kind, f"{type(e).__name__}: {e}", run_id)
                stats["xml_failed"] += 1
                if status == "dead":
                    stats["xml_dead"] += 1
                    if kind in LAST_RESORT_KINDS:   # hết cách lấy XML từ Thuế → bản PDF từ chi tiết GDT
                        last_resort_gdt_copy(store, tokens, task, out_dir)
                log.warning("[%s] XML %s_%s_%s lỗi %s (lần %d) → %s: %s", mst,
                            task["khmshdon"], task["khhdon"], task["shdon"],
                            kind, task["attempts"] + 1, status, e)
        handled += 1
        time.sleep(XML_THROTTLE_SECONDS)
    return handled


def _delay(minutes: int) -> dict:
    """release_tasks(..., delay_minutes=N) chỉ khi N > 0 — giữ chữ ký cũ cho lối `tick`."""
    return {"delay_minutes": minutes} if minutes else {}


# ---------------------------------------------------------------------------
# Bước 3: hàng đợi PDF
# ---------------------------------------------------------------------------

def _backfill_from_xml(task: dict, out_dir: Path) -> None:
    """XML parse trước khi có khóa dlhdon_id (BKAV cần) → đọc lại từ file XML đã lưu."""
    if task.get("dlhdon_id") is not None or not task.get("xml_path"):
        return
    try:
        parsed = xml_parser.parse_xml_bytes((out_dir / task["xml_path"]).read_bytes())
    except (OSError, ValueError) as e:
        log.warning("Không đọc lại được %s: %s", task["xml_path"], e)
        return
    task["dlhdon_id"] = parsed.get("dlhdon_id") or ""


def process_pdf(store, company, run_id, limit, stats, out_dir) -> None:
    mst = company["company_mst"]
    breakers: dict = {}     # mỗi site tra cứu một bộ ngắt riêng
    deferred: list = []     # task bỏ qua vì site đang lỗi → trả lại cuối bước
    handled = 0
    try:
        while handled < limit:
            batch = store.claim_tasks("pdf", mst, min(CLAIM_BATCH, limit - handled))
            if not batch:
                break
            handled += pdf_batch(store, mst, run_id, batch, stats, out_dir, breakers, deferred,
                                 limit - handled)
    finally:
        store.release_tasks(deferred)


def pick_adapter(store, task: dict):
    """
    source_id gắn tay (set-provider) → MSTTCGP. XML không có MSTTCGP (HĐ máy tính tiền) thì
    theo host link tra cứu trong XML, rồi theo NCC quen của người bán (HĐ khác của họ có MSTTCGP:
    vd 294 HĐ MTT của Grab đi cổng Grab của HILO, 23/10).
    """
    adapter = (pdf_providers.get_adapter(task.get("source_id"))
               or pdf_providers.adapter_for_mst_tcgp(task.get("mst_tcgp")))
    if adapter is not None or task.get("mst_tcgp"):
        return adapter
    tt_khac = task.get("tt_khac") if isinstance(task.get("tt_khac"), dict) else {}
    for url in (task.get("lookup_url"), tt_khac.get("PortalLink")):
        adapter = pdf_providers.adapter_for_host(urlsplit(url or "").hostname)
        if adapter is not None:
            return adapter
    nbmst = task.get("nbmst")
    if not nbmst:
        return None
    cache = store.__dict__.setdefault("_seller_tcgp", {})       # 1 truy vấn / người bán / tiến trình
    if nbmst not in cache:
        cache[nbmst] = store.seller_mst_tcgp(nbmst) or ""
    if cache[nbmst]:
        return pdf_providers.adapter_for_mst_tcgp(cache[nbmst])
    # Người bán chưa có HĐ nào có XML → không suy được MSTTCGP. Còn link tra cứu trong mail của
    # chính người bán thì định tuyến theo cổng đó (vd HĐ không mã, Thuế trả 500, mail có link FPT).
    hosts = store.__dict__.setdefault("_seller_hosts", {})
    if nbmst not in hosts:
        hosts[nbmst] = store.seller_link_hosts(nbmst)
    for host in hosts[nbmst]:
        adapter = pdf_providers.adapter_for_lookup_host(host)
        if adapter is not None:
            return adapter
    return None


def _save_portal_xml(store, task, adapter, run_id, out_dir) -> bool:
    """
    HĐ Thuế không có XML (không mã / hthdon=2) mà cổng trả XML cùng nguồn với PDF (vd FPT:
    JSON /api/search có `xml`) → lưu như XML từ mail (nguon='xml_email'), task XML → done.

    XML là phần thêm: lỗi thì chỉ ghi log, KHÔNG làm hỏng PDF vừa lấy được.
    """
    try:
        xml = adapter.fetch_xml(dict(task))
        if not xml or not xml.lstrip().startswith(b"<"):
            return False
        parsed = xml_parser.parse_xml_bytes(xml)
        path = invoice_path(out_dir, "xml", task, task["company_mst"], "xml")
        atomic_write(path, xml)
        rel = path.relative_to(out_dir).as_posix()
    except Exception as e:  # noqa: BLE001  XML là phần thêm: lỗi không làm hỏng PDF vừa lấy
        log.info("[%s] Không lấy được XML bổ sung từ %s: %s", _label(task), adapter.source_id, e)
        return False
    try:
        saved = store.apply_email_xml(task["id"], run_id, rel, hashlib.sha256(xml).hexdigest(),
                                      parsed, parsed.get("nguoi_ban"))
    except Exception as e:  # noqa: BLE001  PDF đã lưu xong; đừng làm task PDF thành lỗi
        log.warning("[%s] Lưu XML bổ sung lỗi (PDF vẫn giữ): %s", _label(task), e)
        return False
    if saved:
        log.info("[%s] XML bổ sung từ %s → %s (HĐ %s %s-%s, nguon=xml_email)",
                 _label(task), adapter.source_id, rel, task["nbmst"], task["khhdon"], task["shdon"])
    return saved


def pdf_batch(store, mst, run_id, batch, stats, out_dir, breakers, deferred,
              limit: int | None = None) -> int:
    """
    Lấy PDF cho 1 mẻ task đã nhận (dùng chung cho `tick`/`pdf` và worker). Site NCC đang
    ngắt mạch, hoặc đã đủ `limit` HĐ gọi site → task vào `deferred` để người gọi trả lại.
    Trả về số HĐ thật sự gọi site NCC.
    """
    handled = 0
    for task in batch:
        adapter = pick_adapter(store, task)
        if adapter is None:
            reason = (f"Chưa có adapter cho MSTTCGP {task.get('mst_tcgp') or '?'}"
                      if not task.get("source_id")
                      else f"source_id {task['source_id']!r} chưa đăng ký trong pdf_providers")
            store.mark_no_source(task, reason, run_id)
            stats["pdf_no_source"] += 1
            continue
        br = breakers.setdefault(adapter.source_id, job_policy.CircuitBreaker())
        if br.open or (limit is not None and handled >= limit):
            deferred.append(task["task_id"])
            continue
        handled += 1        # --limit chỉ tính HĐ thật sự gọi site NCC
        try:
            _backfill_from_xml(task, out_dir)
            pdf = adapter.fetch_pdf(dict(task))
            if not pdf.startswith(b"%PDF") or len(pdf) < 1000:
                raise TaskError("Nội dung tải về không phải PDF hợp lệ", "bad_content")
            path = invoice_path(out_dir, "pdf", task, mst, "pdf")
            atomic_write(path, pdf)
            store.complete_pdf(task, run_id, path.relative_to(out_dir).as_posix(),
                               hashlib.sha256(pdf).hexdigest(), adapter.source_id)
            if not task.get("xml_path") and getattr(adapter, "fetch_xml_with_pdf", False):
                _save_portal_xml(store, task, adapter, run_id, out_dir)
            # Đã ghi DB xong → adapter dọn file thô trong output/manual (FPT JSON, M-Invoice PDF)
            cleanup = getattr(adapter, "cleanup", None)
            if cleanup:
                try:
                    cleanup(dict(task))
                except Exception as e:  # noqa: BLE001  dọn file là phụ, không làm hỏng task
                    log.info("[%s] Không xóa được file thô của %s: %s",
                             _label(task), adapter.source_id, e)
            br.record(True)
            stats["pdf_ok"] += 1
            log.info("[%s] PDF OK %s | bán %s | %s → %s", mst, _label(task), task["nbmst"],
                     adapter.source_id, path.relative_to(out_dir).as_posix())
        except Exception as e:  # noqa: BLE001
            kind = classify(e)
            if kind == "no_portal":
                # Adapter có nhưng chưa biết cổng của người bán: nằm chờ, không tốn lượt
                store.mark_no_source(task, str(e), run_id, kind="no_portal")
                stats["pdf_no_portal"] += 1
                continue
            br.record(False, kind)
            status = store.fail_task(task, kind, f"{type(e).__name__}: {e}", run_id)
            stats["pdf_failed"] += 1
            log.warning("[%s] PDF %s_%s_%s (%s) lỗi %s → %s: %s", mst, task["khmshdon"],
                        task["khhdon"], task["shdon"], adapter.source_id, kind, status, e)
    return handled


# ---------------------------------------------------------------------------
# Lệnh
# ---------------------------------------------------------------------------

def _sub_types() -> list:
    raw = os.getenv("INVOICE_TYPES", "mua-all,ban-all")
    return api_client.expand_invoice_types([t.strip() for t in raw.split(",") if t.strip()])


def _active_companies(store) -> list:
    """Công ty của engine + MST người dùng đã kết nối trên WeInvoice (tự thêm vào `companies`)."""
    try:
        weinvoice_bridge.register_connected_companies(store)
    except Exception:  # noqa: BLE001 — WeInvoice lỗi không được chặn job
        log.exception("WeInvoice: không đăng ký được MST đã kết nối")
    return store.active_companies()


def _companies(store, only: str | None) -> list:
    companies = _active_companies(store)
    if only:
        companies = [c for c in companies if c["company_mst"] == only]
    if not companies:
        log.warning("Chưa có công ty nào: chạy add-company trước")
    return companies


def _without_blocked(store, companies: list, what: str = "phần GDT") -> list:
    """Bỏ các MST có tài khoản Thuế đang bị chặn đăng nhập (Thuế đã từ chối 1 lần): không nhận việc GDT, không ghi lỗi
    lặp lại mỗi lượt — chỉ 1 dòng tóm tắt. Chặn mở khi khách kết nối lại thành công ở form WeInvoice (login-test xoá
    chặn, hoặc `register_connected_companies` → `clear_reconnected_blocks` lúc lấy danh sách công ty)."""
    try:
        blocked = gdt_login_guard.blocked_companies(store)
    except Exception:  # noqa: BLE001 — không đọc được thì để TokenProvider tự chặn từng công ty
        log.exception("Không đọc được danh sách chặn đăng nhập GDT")
        return companies
    skipped = [c["company_mst"] for c in companies if c["company_mst"] in blocked]
    if skipped:
        log.info("Bỏ qua %s của %d MST bị chặn đăng nhập Thuế (chờ khách cập nhật mật khẩu trên WeInvoice): %s",
                 what, len(skipped), ", ".join(skipped))
    return [c for c in companies if c["company_mst"] not in blocked]


def run_sweep(store, companies, month: str | None) -> bool:
    """Quét lại toàn bộ 1 tháng (mặc định tháng trước) để bắt HĐ lên GDT muộn."""
    first, last = job_policy.month_bounds(month, today_vn())
    run_id = store.start_run("sweep")
    all_stats, ok = {}, True
    try:
        for company in companies:
            stats = Counter()
            store.begin_run_company(run_id, company["company_mst"])
            breaker = job_policy.CircuitBreaker()
            try:
                sync_lists(store, company, TokenProvider(store, company, stats), _sub_types(),
                           lambda _st: job_policy.chunk_range(first, last), breaker, stats,
                           move_cursor=False)
            except LoginError as e:
                stats["login_error"] = str(e)
                log.error("[%s] sweep: %s", company["company_mst"], e)
            ok = ok and not stats["sync_errors"] and "login_error" not in stats and not breaker.open
            all_stats[company["company_mst"]] = dict(stats)
            store.finish_run_company(run_id, company["company_mst"],
                                     _company_status(stats, breaker), dict(stats))
            log.info("[%s] sweep %s→%s: %d HĐ mới", company["company_mst"], first, last,
                     stats["new_invoices"])
    finally:
        store.finish_run(run_id, "ok" if ok else "partial",
                         {"month": f"{first:%Y-%m}", "companies": all_stats})
    return ok


def _company_status(stats, breaker=None) -> str:
    """Trạng thái 1 công ty trong 1 lượt, cho job_run_companies.

    'error' = công ty đó không làm được gì (không đăng nhập được GDT); 'partial' = có
    phần chạy được nhưng có HĐ lỗi hoặc GDT/site NCC lỗi liên tiếp phải dừng sớm.
    """
    if "login_error" in stats:
        return "error"
    if (stats["sync_errors"] or stats["xml_failed"] or stats["pdf_failed"]
            or (breaker is not None and breaker.open)):
        return "partial"
    return "ok"


def _requeue_pending_inputs(store) -> int:
    """Adapter có file người tải tay trong hộp chờ (FPT JSON, M-Invoice PDF…) → HĐ 'no_portal' thử lại."""
    total = 0
    for source_id in pdf_providers.available():
        adapter = pdf_providers.get_adapter(source_id)
        if not getattr(adapter, "has_pending_input", lambda: False)():
            continue
        for mst_tcgp in adapter.mst_tcgp:
            n = store.requeue("no_source", task_type="pdf", mst_tcgp=mst_tcgp, error_kind="no_portal")
            if n:
                log.info("%s có file chờ nhập → %d HĐ MSTTCGP %s quay lại hàng đợi PDF",
                         source_id, n, mst_tcgp)
            total += n
    return total


def _pending_input_signature() -> tuple:
    """Tên file trong các hộp chờ (adapter nào có). Rỗng = không có gì mới để nhập."""
    sig = []
    for source_id in pdf_providers.available():
        adapter = pdf_providers.get_adapter(source_id)
        names = getattr(adapter, "pending_input_signature", lambda: ())()
        if names:
            sig.append((source_id, tuple(names)))
    return tuple(sig)


def _prepare_queues(store) -> None:
    reclaimed = store.reclaim_stale()
    if reclaimed:
        log.info("Thu hồi %d task kẹt từ lượt trước", reclaimed)
    # Đơn vị cung cấp HĐĐT vừa có adapter (code mới) → HĐ đang chờ 'no_source' chạy lại
    for mst_tcgp in pdf_providers.supported_mst_tcgp():
        n = store.requeue("no_source", task_type="pdf", mst_tcgp=mst_tcgp,
                          error_kind="no_source")      # 'no_portal' chờ bổ sung cổng thủ công
        if n:
            log.info("MSTTCGP %s đã có adapter → %d HĐ quay lại hàng đợi PDF", mst_tcgp, n)
    # Adapter nhận file người tải tay (vd FPT: JSON /api/search) có file mới → HĐ 'no_portal' thử lại
    _requeue_pending_inputs(store)
    # HĐ máy tính tiền không có MSTTCGP: định tuyến được (link / NCC quen của người bán) → chạy lại
    routable = [t["task_id"] for t in store.no_source_without_tcgp() if pick_adapter(store, t) is not None]
    n = store.requeue_tasks(routable)
    if n:
        log.info("HĐ không có MSTTCGP đã định tuyến được NCC → %d HĐ quay lại hàng đợi PDF", n)


def cmd_pdf(store, args) -> int:
    """Chỉ chạy hàng đợi PDF: không đăng nhập GDT, không tốn captcha GDT."""
    if not store.try_lock():
        log.info("Đang có lượt chạy khác → thoát")
        return 0
    try:
        _prepare_queues(store)
        out_dir = output_dir()
        run_id = store.start_run("pdf")
        all_stats, overall = {}, "ok"
        try:
            for company in _companies(store, args.company):
                mst = company["company_mst"]
                stats = Counter()
                store.begin_run_company(run_id, mst)
                process_pdf(store, company, run_id, args.limit, stats, out_dir)
                if stats["pdf_failed"]:
                    overall = "partial"
                all_stats[mst] = dict(stats)
                store.finish_run_company(run_id, mst, _company_status(stats), dict(stats))
                log.info("[%s] PDF xong: %s", mst, dict(stats))
        except Exception:
            overall = "error"
            raise
        finally:
            store.finish_run(run_id, overall, {"companies": all_stats})
        log_box(store)
        return 0
    finally:
        store.unlock()


def run_mail_step(store, run_id, out_dir, days: int | None = None, limit: int | None = None):
    """Đọc mail hóa đơn (nếu .env có INVOICE_MAIL_*). Trả về Counter, hoặc None khi chưa cấu hình."""
    stats = Counter()
    try:
        cfg = mail_ingest.mail_config()
    except mail_ingest.MailConfigError as e:          # cấu hình sai: báo, không làm hỏng cả lượt tick
        stats["login_error"] = f"Cấu hình mail: {e}"
        log.error("Mail: %s", e)
        return stats
    if cfg is None:
        return None
    for folder in cfg["folders"]:
        try:
            with mail_ingest.open_mailbox(cfg, folder) as mb:
                mail_ingest.run(store, mb, out_dir, run_id, days or cfg["days"], stats, limit)
        except mail_reader.MailError as e:
            stats["login_error"] = str(e)
            log.error("Mail [%s]: %s", folder, e)
    # Mail chỉ có link/mã → adapter của cổng tra cứu (1 lần mỗi lượt, sau khi đọc xong mọi thư mục)
    mail_ingest.process_links(store, out_dir, run_id, stats, limit)
    log.info("Mail xong: %s", dict(stats))
    return stats


def cmd_mail(store, args) -> int:
    """Chỉ đọc mail hóa đơn (không GDT, không site NCC)."""
    try:
        if mail_ingest.mail_config() is None:
            log.error("Chưa cấu hình mail: thiếu INVOICE_MAIL_USER trong .env (xem .env.example)")
            return 2
    except mail_ingest.MailConfigError as e:
        log.error("Cấu hình mail: %s", e)
        return 2
    if not store.try_lock():
        log.info("Đang có lượt chạy khác → thoát")
        return 0
    try:
        run_id = store.start_run("mail")
        stats = Counter()
        try:
            stats = run_mail_step(store, run_id, output_dir(), args.days, args.limit)
        finally:
            bad = stats["mail_error"] or "login_error" in stats
            store.finish_run(run_id, "partial" if bad else "ok", {"mail": dict(stats)})
        return 1 if "login_error" in stats else 0
    finally:
        store.unlock()


def run_xml_step(store, companies, run_id, out_dir, xml_limit: int) -> tuple:
    """
    Phần GDT (dùng chung cho `tick` và `xml`): ngày 5/15 quét lại tháng trước; đồng bộ danh sách
    30 ngày gần nhất; tải XML trong hàng đợi. Trả về ({MST: Counter}, ok).
    """
    today = today_vn()
    if today.day in job_policy.SWEEP_DAYS and not store.last_ok_run("sweep", today):
        log.info("Hôm nay ngày %d → quét lại tháng trước", today.day)
        run_sweep(store, companies, None)
    per_company, ok = {}, True
    for company in companies:
        mst = company["company_mst"]
        stats = per_company[mst] = Counter()
        store.begin_run_company(run_id, mst)
        tokens = TokenProvider(store, company, stats)
        breaker = job_policy.CircuitBreaker()
        try:
            sync_lists(store, company, tokens, _sub_types(),
                       lambda st: job_policy.sync_windows(store.get_cursor(mst, st), today),
                       breaker, stats)
            process_xml(store, company, tokens, breaker, run_id, xml_limit, stats, out_dir)
        except LoginError as e:
            stats["login_error"] = str(e)
            log.error("[%s] %s", mst, e)
        if breaker.open:
            stats["stopped_early"] = 1
            log.warning("[%s] GDT lỗi liên tiếp → dừng phần GDT, chờ lượt sau", mst)
        if stats["sync_errors"] or "login_error" in stats or breaker.open:
            ok = False
        store.finish_run_company(run_id, mst, _company_status(stats, breaker), dict(stats))
    return per_company, ok


def cmd_xml(store, args) -> int:
    """Chỉ phần GDT: đồng bộ danh sách + tải XML. Không đọc mail, không gọi site NCC."""
    if not store.try_lock():
        log.info("Đang có lượt chạy khác → thoát")
        return 0
    try:
        _prepare_queues(store)
        companies = _without_blocked(store, _companies(store, args.company))
        run_id = store.start_run("xml")
        per_company, ok = {}, False
        try:
            per_company, ok = run_xml_step(store, companies, run_id, output_dir(), args.limit)
            for mst, stats in per_company.items():
                log.info("[%s] XML xong: %s", mst, dict(stats))
        except Exception:
            store.finish_run(run_id, "error", {"companies": {m: dict(s) for m, s in per_company.items()}})
            raise
        store.finish_run(run_id, "ok" if ok else "partial",
                         {"companies": {m: dict(s) for m, s in per_company.items()}})
        log_box(store)
        return 0 if ok else 1
    finally:
        store.unlock()


def cmd_tick(store, args) -> int:
    if not store.try_lock():
        log.info("Đang có lượt chạy khác → thoát")
        return 0
    try:
        _prepare_queues(store)
        companies = _companies(store, args.company)
        out_dir = output_dir()
        run_id = store.start_run("tick")
        all_stats, overall, mail_stats = {}, "ok", None
        per_company = {}
        try:
            # 1. GDT: danh sách + XML  (= lệnh `xml`)
            per_company, gdt_ok = run_xml_step(store, _without_blocked(store, companies), run_id, out_dir,
                                               args.xml_limit)
            if not gdt_ok:
                overall = "partial"
            # 2. Mail: XML cho HĐ Thuế không có XML + PDF đính kèm (trước bước PDF → đỡ gọi site NCC)
            mail_stats = run_mail_step(store, run_id, out_dir)
            if mail_stats and (mail_stats["mail_error"] or "login_error" in mail_stats):
                overall = "partial"
            # 3. PDF từ site tra cứu của NCC  (= lệnh `pdf`)
            for company in companies:
                mst = company["company_mst"]
                stats = per_company.setdefault(mst, Counter())   # MST bị chặn GDT vẫn lấy PDF từ NCC
                store.begin_run_company(run_id, mst)
                process_pdf(store, company, run_id, args.pdf_limit, stats, out_dir)
                all_stats[mst] = dict(stats)
                store.finish_run_company(run_id, mst, _company_status(stats), dict(stats))
                log.info("[%s] xong: %s", mst, dict(stats))
        except Exception:
            overall = "error"
            raise
        finally:
            store.finish_run(run_id, overall, {"companies": all_stats,
                                               "mail": dict(mail_stats) if mail_stats else None})
        log_box(store)
        return 0
    finally:
        store.unlock()


# ---------------------------------------------------------------------------
# Mô hình hàng đợi: sync-lists (3 lần/ngày) sinh việc, worker chạy liên tục làm việc
# ---------------------------------------------------------------------------

def cmd_sync_lists(store, args) -> int:
    """
    Chỉ lấy danh sách GDT → HĐ mới vào hộp chờ XML. Không tải XML (việc của worker).
    Ngày 5/15 quét lại tháng trước như `tick`. Khóa riêng: không chạy chồng chính nó,
    nhưng không chặn worker hay `tick`.
    """
    from invoice_store import SYNC_LOCK_KEY
    if not store.try_lock(SYNC_LOCK_KEY):
        log.info("sync-lists khác đang chạy → thoát")
        return 0
    try:
        companies = _without_blocked(store, _companies(store, args.company))
        today = today_vn()
        if today.day in job_policy.SWEEP_DAYS and not store.last_ok_run("sweep", today):
            log.info("Hôm nay ngày %d → quét lại tháng trước", today.day)
            run_sweep(store, companies, None)
        run_id = store.start_run("sync-lists")
        all_stats, ok = {}, True
        try:
            for company in companies:
                mst = company["company_mst"]
                stats = Counter()
                store.begin_run_company(run_id, mst)
                breaker = job_policy.CircuitBreaker()
                try:
                    sync_lists(store, company, TokenProvider(store, company, stats), _sub_types(),
                               lambda st, m=mst: job_policy.sync_windows(store.get_cursor(m, st), today),
                               breaker, stats)
                except LoginError as e:
                    stats["login_error"] = str(e)
                    log.error("[%s] %s", mst, e)
                if stats["sync_errors"] or "login_error" in stats or breaker.open:
                    ok = False
                all_stats[mst] = dict(stats)
                store.finish_run_company(run_id, mst, _company_status(stats, breaker), dict(stats))
                log.info("[%s] danh sách xong: GDT trả %d HĐ, mới %d vào hộp chờ",
                         mst, stats["listed"], stats["new_invoices"])
        finally:
            store.finish_run(run_id, "ok" if ok else "partial", {"companies": all_stats})
        log_box(store)
        return 0 if ok else 1
    finally:
        store.unlock(SYNC_LOCK_KEY)


class _WorkerRun:
    """
    1 dòng job_runs cho 1 "đợt" việc của worker: mở khi nhận được việc, đóng khi hộp chờ
    rỗng hoặc đã quá ROLL_SECONDS. Worker ngồi chờ không sinh dòng nào. Token và bộ ngắt
    mạch GDT sống theo đợt, nên giới hạn số lần đăng nhập của TokenProvider cũng reset
    theo đợt chứ không khóa chết worker chạy nhiều ngày.
    """
    ROLL_SECONDS = 3600

    def __init__(self, store, command: str):
        self.store, self.command = store, command
        self.run_id = None

    def ensure(self) -> int:
        if self.run_id is None:
            self.run_id = self.store.start_run(self.command)
            self.started = time.monotonic()
            self.stats: dict = {}
            self.tokens: dict = {}
            self.gdt_breakers: dict = {}
            self.pdf_breakers: dict = {}
        return self.run_id

    def due(self) -> bool:
        return self.run_id is not None and time.monotonic() - self.started > self.ROLL_SECONDS

    def stats_for(self, mst: str) -> Counter:
        if mst not in self.stats:
            self.stats[mst] = Counter()
            self.store.begin_run_company(self.run_id, mst)
        return self.stats[mst]

    def save(self, mst: str) -> None:
        stats = self.stats[mst]
        self.store.finish_run_company(self.run_id, mst,
                                      _company_status(stats, self.gdt_breakers.get(mst)), dict(stats))

    def close(self, status: str | None = None) -> None:
        if self.run_id is None:
            return
        if status is None:
            status = ("partial" if any(_company_status(s, self.gdt_breakers.get(m)) != "ok"
                                       for m, s in self.stats.items()) else "ok")
        self.store.finish_run(self.run_id, status,
                              {"companies": {m: dict(s) for m, s in self.stats.items()}})
        self.run_id = None


WORKER_PER_COMPANY = 20     # mỗi công ty tối đa bấy nhiêu HĐ mỗi mẻ → xoay vòng
WORKER_BATCH = 200          # tổng HĐ mỗi mẻ
WORKER_IDLE_SECONDS = 60    # hộp chờ rỗng → ngủ chừng này rồi xem lại
COOLDOWN_MINUTES = 15       # công ty không đăng nhập được / GDT lỗi liên tiếp → nghỉ
BLOCK_CHECK_SECONDS = 60    # worker XML đọc lại danh sách MST bị chặn đăng nhập (chỉ đọc DB)
DEFER_MINUTES = 10          # site NCC đang ngắt mạch → hẹn task lại sau
DB_RETRY_FIRST = 5          # mất kết nối DB → chờ chừng này giây rồi nối lại, mỗi lần trượt gấp đôi
DB_RETRY_MAX = 300          # ... tối đa chừng này giây giữa 2 lần thử


class DbConnectionLost(Exception):
    """Worker mất kết nối DB giữa mẻ: task mẻ đó và dòng job_runs đang mở chưa trả/đóng được."""

    def __init__(self, task_ids: list, run_id):
        super().__init__(f"mất kết nối DB ({len(task_ids)} task đang chạy dở)")
        self.task_ids = task_ids
        self.run_id = run_id


def wait_for_db(store, *, first: float = DB_RETRY_FIRST, max_wait: float = DB_RETRY_MAX,
                sleep=time.sleep) -> int:
    """Nối lại DB tới khi được (máy chủ DB khởi động lại thường mất vài chục giây). Trả số lần thử."""
    delay, tries = first, 0
    while True:
        sleep(delay)
        tries += 1
        try:
            store.reconnect()
        except Exception as e:  # noqa: BLE001 — DB chưa lên: thử lại, không làm chết worker
            log.warning("Nối lại DB lần %d chưa được (%s: %s) → thử lại sau %d s",
                        tries, type(e).__name__, str(e).strip()[:200], min(delay * 2, max_wait))
            delay = min(delay * 2, max_wait)
            continue
        log.info("Đã nối lại DB sau %d lần thử", tries)
        return tries


def _refresh_blocked(store, before: set) -> set:
    """MST bị chặn đăng nhập Thuế (sau khi tự bỏ chặn MST khách đã kết nối lại trên WeInvoice). Ghi log khi đổi."""
    try:
        weinvoice_bridge.clear_reconnected_blocks(store)
    except Exception:  # noqa: BLE001
        log.exception("WeInvoice: không kiểm được MST đã kết nối lại")
    try:
        rows = gdt_login_guard.blocked_companies(store)
    except Exception:  # noqa: BLE001 — giữ danh sách cũ
        log.exception("Không đọc được danh sách chặn đăng nhập GDT")
        return before
    now = set(rows)
    for mst in sorted(now - before):
        log.warning("[%s] %s → worker XML không nhận việc của MST này", mst, gdt_login_guard.describe(rows[mst]))
    for mst in sorted(before - now):
        log.info("[%s] đã bỏ chặn đăng nhập (khách kết nối lại / unblock-login) → worker XML chạy tiếp", mst)
    return now


def run_worker(store, task_type: str, out_dir: Path, *, per_company: int = WORKER_PER_COMPANY,
               batch: int = WORKER_BATCH, idle: float = WORKER_IDLE_SECONDS, once: bool = False,
               stop=lambda: False) -> int:
    """
    Rút hộp chờ `task_type` ('xml' | 'pdf') liên tục, xoay vòng qua các công ty.
    `once`: hộp chờ rỗng thì thoát (để chạy thử / test) thay vì ngủ chờ việc mới.
    Không dùng khóa toàn cục: nhiều worker chạy song song, SKIP LOCKED lo phần chia việc.
    """
    run = _WorkerRun(store, f"worker-{task_type}")
    cooldown: dict = {}         # MST → time.monotonic() hết nghỉ
    blocked: set = set()        # MST bị chặn đăng nhập Thuế: worker XML không nhận việc (14/12)
    blocked_checked = 0.0
    claimed: list = []
    last_input_sig: tuple = ()  # hộp chờ file tay (FPT JSON / M-Invoice PDF) đã requeue lần trước
    log_month = f"{today_vn():%Y-%m}"
    reclaimed = store.reclaim_stale()
    if reclaimed:
        log.info("Thu hồi %d task kẹt", reclaimed)
    try:
        while not stop():
            if run.due():
                run.close()
            if f"{today_vn():%Y-%m}" != log_month:     # chạy qua đầu tháng → sang file log mới
                log_month = f"{today_vn():%Y-%m}"
                if logging.getLogger().handlers:
                    _setup_logging()
            now = time.monotonic()
            for m in [m for m, until in cooldown.items() if until <= now]:
                del cooldown[m]
            if task_type == "xml" and now - blocked_checked >= BLOCK_CHECK_SECONDS:
                blocked_checked = now
                blocked = _refresh_blocked(store, blocked)
            claimed = store.claim_round_robin(task_type, per_company, batch,
                                              exclude_msts=list(set(cooldown) | blocked))
            if not claimed:
                run.close()
                # Hộp chờ rỗng nhưng có file script vừa thả vào (FPT JSON, M-Invoice PDF) → requeue
                # rồi nhận việc ngay. Chỉ khi danh sách file ĐỔI: file không khớp HĐ nào nằm lại
                # mãi cũng không làm requeue toàn bộ task mỗi phút.
                if task_type == "pdf" and not once:
                    sig = _pending_input_signature()
                    if sig and sig != last_input_sig:
                        last_input_sig = sig
                        if _requeue_pending_inputs(store):
                            continue
                if once:
                    break
                time.sleep(idle)
                continue

            run_id = run.ensure()
            if task_type == "pdf" and not run.stats:
                _prepare_queues(store)          # NCC vừa có adapter → HĐ no_source quay lại
            companies = {c["company_mst"]: c for c in _active_companies(store)}
            groups: dict = {}
            for task in claimed:
                groups.setdefault(task["company_mst"], []).append(task)

            for mst, tasks in groups.items():
                company = companies.get(mst)
                # Công ty đã tắt (active=false, vd tài khoản Thuế bị khoá) chỉ dừng phần XML — cần đăng nhập
                # GDT. PDF lấy từ cổng NCC / mail không đụng tới Thuế nên vẫn chạy (trước 20/11 bị hoãn
                # 15 phút mãi mãi: 0318793907 kẹt 151 HĐ PDF).
                if company is None and task_type == "xml":
                    store.release_tasks([t["task_id"] for t in tasks], delay_minutes=COOLDOWN_MINUTES)
                    continue
                stats = run.stats_for(mst)
                if task_type == "xml":
                    tokens = run.tokens.setdefault(mst, TokenProvider(store, company, stats))
                    breaker = run.gdt_breakers.setdefault(mst, job_policy.CircuitBreaker())
                    try:
                        xml_batch(store, company, tokens, breaker, run_id, tasks, stats, out_dir,
                                  release_delay=COOLDOWN_MINUTES)
                    except LoginError as e:
                        stats["login_error"] = str(e)
                        cooldown[mst] = time.monotonic() + COOLDOWN_MINUTES * 60
                        blocked_checked = 0.0           # vừa bị chặn → vòng sau loại MST khỏi hộp chờ, không lặp lỗi
                        log.error("[%s] %s → nghỉ %d phút", mst, e, COOLDOWN_MINUTES)
                    if breaker.open:
                        stats["stopped_early"] = 1
                        cooldown[mst] = time.monotonic() + COOLDOWN_MINUTES * 60
                        run.gdt_breakers[mst] = job_policy.CircuitBreaker()
                        log.warning("[%s] GDT lỗi liên tiếp → nghỉ %d phút", mst, COOLDOWN_MINUTES)
                else:
                    deferred: list = []
                    try:
                        pdf_batch(store, mst, run_id, tasks, stats, out_dir, run.pdf_breakers, deferred)
                    finally:
                        store.release_tasks(deferred, delay_minutes=DEFER_MINUTES)
                run.save(mst)
            claimed = []
        return 0
    except BaseException as e:
        ids = [t["task_id"] for t in claimed]
        if isinstance(e, Exception) and is_connection_error(e):
            # Kết nối chết: chưa trả task / đóng lượt được → để người gọi làm sau khi nối lại
            run_id, run.run_id = run.run_id, None
            raise DbConnectionLost(ids, run_id) from e
        # Ctrl+C / lỗi bất ngờ: trả mọi task mẻ này còn 'running' (task đã xong không bị đụng)
        store.release_tasks(ids)
        run.close("error")
        raise
    finally:
        run.close()


def cmd_worker(store, args, *, wait=wait_for_db) -> int:
    log.info("Worker %s bắt đầu (mỗi công ty %d HĐ/mẻ, tối đa %d HĐ/mẻ)%s",
             args.type, args.per_company, args.batch, ", chạy tới khi hộp chờ rỗng" if args.once else "")
    unreleased: list = []           # task / lượt bỏ dở lúc mất DB, trả lại sau khi nối được
    open_runs: list = []
    while True:
        try:
            if unreleased:
                store.release_tasks(unreleased)
                unreleased = []
            while open_runs:
                store.finish_run(open_runs[0], "error", {"db_connection_lost": 1})
                open_runs.pop(0)
            return run_worker(store, args.type, output_dir(), per_company=args.per_company,
                              batch=args.batch, idle=args.idle, once=args.once)
        except KeyboardInterrupt:
            log.info("Worker %s dừng (Ctrl+C)", args.type)
            return 0
        except Exception as e:
            # Máy chủ DB khởi động lại / rớt mạng (16/11/2026 cả 3 worker chết vì việc này):
            # nối lại rồi chạy tiếp thay vì thoát (Task Scheduler không bật lại tiến trình thoát mã 1)
            if isinstance(e, DbConnectionLost):
                unreleased += e.task_ids
                if e.run_id is not None:
                    open_runs.append(e.run_id)
                cause = e.__cause__
            elif is_connection_error(e):
                cause = e
            else:
                raise
            log.error("Worker %s mất kết nối DB (%s: %s) → chờ nối lại", args.type,
                      type(cause).__name__, str(cause).strip()[:200])
            wait(store)


def cmd_sweep(store, args) -> int:
    if not store.try_lock():
        log.info("Đang có lượt chạy khác → thoát")
        return 0
    try:
        return 0 if run_sweep(store, _without_blocked(store, _companies(store, args.company)), args.month) else 1
    finally:
        store.unlock()


def cmd_status(store, args) -> int:
    rep = store.status_report()
    print("\nHộp chờ (task_type / status / số lượng):")
    for r in rep["counts"]:
        print(f"  {r['task_type']:4} {r['status']:10} {r['n']:>6}")
    if rep["errors"]:
        print("\nLỗi đang chờ thử lại / đã bỏ:")
        for r in rep["errors"]:
            print(f"  {r['task_type']:4} {r['status']:8} {r['error_kind']:12} {r['n']:>6}")
    if rep["providers"]:
        print("\nĐơn vị cung cấp HĐĐT chưa có adapter PDF:")
        for r in rep["providers"]:
            print(f"  MSTTCGP {r['mst_tcgp'] or '?':14} {r['n']:>5} HĐ  {r['name'] or ''}"
                  f"  {r['lookup_url'] or ''}")
    if rep["summary_only"]:
        total = sum(r["n"] for r in rep["summary_only"])
        print(f"\nHĐ chỉ có dữ liệu tổng hợp trên Thuế (hthdon=2 / HĐ không mã GDT trả 500, "
              f"không có XML) — {total} HĐ, "
              f"đã lưu phần đầu HĐ, chờ nguồn khác (email/file):")
        for r in rep["summary_only"]:
            print(f"  người bán {r['nbmst']:16} {r['n']:>5} HĐ  {r['nbten'] or ''}")
    if rep["no_portal"]:
        print("\nNgười bán chưa biết cổng tra cứu (bổ sung vào SELLER_PORTALS, xem 'Website tra cứu'"
              " in trên hóa đơn, rồi chạy: requeue --status no_source --mst-tcgp <MSTTCGP>):")
        for r in rep["no_portal"]:
            # HĐ MTT không có MSTTCGP trong XML → mst_tcgp NULL
            print(f"  MSTTCGP {r['mst_tcgp'] or '?':12} người bán {r['nbmst']:14} {r['n']:>5} HĐ  {r['nbten'] or ''}")
    if rep["mails"]:
        print("\nMail hóa đơn (theo trạng thái):",
              ", ".join(f"{r['status']} {r['n']}" for r in rep["mails"]))
        print("  File từ mail:", ", ".join(f"{r['kind']}/{r['status']} {r['n']}" for r in rep["mail_files"]))
    if rep["mail_links"]:
        print("\nLink tra cứu trong mail chưa xử lý (theo cổng):")
        for r in rep["mail_links"]:
            print(f"  {r['host']:40} {r['n']:>4} link, {r['with_code']:>4} có mã")
    print("\nLượt chạy gần nhất:")
    for r in rep["runs"]:
        started = r["started_at"].astimezone(VN_TZ).strftime("%d/%m %H:%M")
        print(f"  #{r['id']:<5} {r['command']:6} {started}  {r['status'] or 'đang chạy'}")
    return 0


def cmd_requeue(store, args) -> int:
    n = store.requeue(args.status, task_type=args.type, mst_tcgp=args.mst_tcgp)
    print(f"Đã đưa {n} task về hàng đợi")
    return 0


def cmd_login_blocks(store, args) -> int:
    rows = gdt_login_guard.list_blocks(store)
    if not rows:
        print("Không có tài khoản nào đang bị chặn đăng nhập.")
        return 0
    for r in rows:
        print(f"{r['gdt_username']:<20} MST {r['company_mst'] or '-':<15} {r['reason']:<16} "
              f"từ {gdt_login_guard.vn_time(r['blocked_at'])}, đã chặn {r['hits']} lần | {r['message']}")
    print("Job/worker không đăng nhập các tài khoản trên với BẤT KỲ mật khẩu nào. Tự mở khi khách kết nối lại "
          "thành công trên WeInvoice; mở tay (MST chỉ dùng .env, đã sửa .env / mở khóa ở Thuế): "
          "unblock-login --username X | --mst X")
    return 0


def cmd_unblock_login(store, args) -> int:
    if not (args.username or args.mst):
        log.error("Cần --username hoặc --mst")
        return 2
    done = gdt_login_guard.unblock(store, args.username, args.mst)
    print(f"Đã bỏ chặn và bật lại: {', '.join(done) or '(không có gì)'}")
    return 0


def cmd_clean_temp(store, args) -> int:
    """Xóa ZIP gốc trong <out>/temp/ (mặc định: chỉ HĐ đã có PDF Thuế; --all: cả HĐ đã có PDF gốc)."""
    out_dir = output_dir()
    include_without_gdt = getattr(args, "all", False)
    rows = store.temp_zip_candidates(getattr(args, "company", None),
                                     include_without_gdt=include_without_gdt)
    found: list[tuple[Path, int, bool]] = []
    total = with_gdt = 0
    for row in rows:
        p = invoice_path(out_dir, "temp", row, row["company_mst"], "zip")
        try:
            size = p.stat().st_size
        except OSError:
            continue
        has_gdt = bool(row.get("has_gdt_pdf"))
        found.append((p, size, has_gdt))
        total += size
        with_gdt += has_gdt
    print(f"ZIP có thể xóa trong temp/: {len(found)} file, {total / 1024 / 1024:.1f} MB "
          f"(đã có PDF Thuế: {with_gdt}; chưa có PDF Thuế nhưng đã có PDF gốc: {len(found) - with_gdt})")
    for p, size, _ in found[:5]:
        print(f"  {p.relative_to(out_dir).as_posix()}  {size / 1024:.0f} KB")
    if not found:
        return 0
    if not args.apply:
        print("Chạy lại với --apply để xóa." + ("" if include_without_gdt else
              " (Thêm --all để xóa cả ZIP chưa dựng PDF Thuế — khi đó không dựng lại được bản Thuế.)"))
        return 0
    removed = freed = 0
    for p, size, _ in found:
        try:
            p.unlink()
            removed += 1
            freed += size
        except OSError as e:                       # file đang bị giữ
            log.warning("Không xóa được %s: %s", p, e)
    print(f"Đã xóa {removed}/{len(found)} ZIP, giải phóng {freed / 1024 / 1024:.1f} MB")
    if include_without_gdt:
        print("Lưu ý: ZIP của HĐ chưa có PDF Thuế đã xóa → `gdt-pdf` không dựng lại được cho các HĐ đó.")
    return 0


def cmd_gdt_pdf(store, args) -> int:
    """Dựng bù PDF của Thuế từ ZIP đã lưu ở <out>/temp/ (không gọi GDT).
    `--detail`: HĐ không có XML — dựng từ chi tiết GDT đã lưu trong DB."""
    out_dir = output_dir()
    if args.detail:
        rows = store.detail_pdf_candidates(args.company, args.limit, redo=args.redo)
        done = sum(1 for r in rows if save_detail_pdf(store, dict(r), out_dir))
        print(f"PDF của Thuế từ chi tiết GDT: dựng {done}, lỗi {len(rows) - done} — trên {len(rows)} HĐ")
        return 0 if done == len(rows) else 1
    rows = store.gdt_pdf_candidates(args.company, args.limit, include_with_pdf=args.all, redo=args.redo)
    done = no_zip = failed = 0
    for i, row in enumerate(rows, 1):
        task = {**row, "id": row["id"]}
        zp = invoice_path(out_dir, "temp", task, row["company_mst"], "zip")
        if not zp.is_file():
            no_zip += 1
            continue
        if save_gdt_pdf(store, task, row["company_mst"], zp.read_bytes(), out_dir):
            done += 1
        else:
            failed += 1
        if i % 200 == 0:
            log.info("PDF của Thuế: %d/%d (dựng %d, thiếu ZIP %d, lỗi %d)", i, len(rows), done, no_zip, failed)
    print(f"PDF của Thuế: dựng {done}, thiếu ZIP {no_zip} (ZIP ở máy khác / INVOICE_SAVE_ZIP=0), lỗi {failed} "
          f"— trên {len(rows)} HĐ")
    return 0 if not failed else 1


def cmd_gdt_detail(store, args) -> int:
    """
    Xem chi tiết trên GDT cho HĐ Thuế không có XML, đã hết cách lấy XML (task XML `summary_only`, hoặc `dead`
    vì 500 hết lượt / không tồn tại hồ sơ gốc), chưa xem lần nào: lưu phần đầu + dòng hàng (nguon='gdt_detail')
    + PDF Thuế. HĐ `summary_only` mà GDT báo không gửi theo bảng tổng hợp (hthdon≠2) → đưa task XML về hộp chờ
    để tải lại XML. Gọi GDT bằng token đang có, hết hạn thì đăng nhập như job.
    """
    rows = store.gdt_detail_candidates(args.company, args.limit, redo=args.redo)
    out_dir = output_dir()
    companies = {c["company_mst"]: c for c in _without_blocked(store, store.active_companies(), "chi tiết GDT")}
    stats = Counter()
    run_id = store.start_run("gdt-detail")
    by_company: dict[str, list] = {}
    for r in rows:
        by_company.setdefault(r["company_mst"], []).append(r)
    log.info("Chi tiết GDT: %d HĐ của %d công ty", len(rows), len(by_company))
    for mst, tasks in by_company.items():
        if mst not in companies:
            continue
        tokens = TokenProvider(store, companies[mst], stats)
        breaker = job_policy.CircuitBreaker()
        for i, task in enumerate(tasks):
            if breaker.open:
                log.warning("[%s] GDT lỗi liên tiếp → dừng công ty này, còn %d HĐ", mst, len(tasks) - i)
                stats["skipped"] += len(tasks) - i
                break
            try:
                js = fetch_gdt_detail(store, tokens, task, raise_errors=True, out_dir=out_dir,
                                      last_resort=task.get("task_status") == "dead")
            except LoginError as e:
                log.warning("[%s] Không đăng nhập được GDT: %s → bỏ qua %d HĐ", mst, e, len(tasks) - i)
                stats["skipped"] += len(tasks) - i
                break
            except Exception as e:  # noqa: BLE001
                kind = classify(e)
                breaker.record(False, kind)
                stats["failed"] += 1
                log.warning("[%s] Chi tiết GDT %s lỗi %s: %s", mst, _label(task), kind, e)
                if kind == "rate_limit":
                    wait = min(RATE_LIMIT_PAUSE_SECONDS * 2 ** (breaker.consecutive - 1), RATE_LIMIT_PAUSE_MAX)
                    log.warning("[%s] GDT 429 → nghỉ %d s", mst, wait)
                    time.sleep(wait)
                time.sleep(XML_THROTTLE_SECONDS)
                continue
            breaker.record(True)
            if js is None:
                stats["not_saved"] += 1
            elif gdt_detail.summary_table(js):
                stats["summary"] += 1
            elif task.get("task_error_kind") != "summary_only":
                stats["no_xml"] += 1     # XML task đã dead (hết lượt / không tồn tại hồ sơ gốc): không requeue
            else:
                store.requeue_tasks([task["task_id"]])
                stats["full_requeued"] += 1
                log.info("[%s] %s không gửi theo bảng tổng hợp (hthdon=%s) → tải lại XML", mst, _label(task),
                         js.get("hthdon"))
            time.sleep(XML_THROTTLE_SECONDS)
    summary = {k: stats[k] for k in ("summary", "full_requeued", "no_xml", "not_saved", "failed", "skipped")}
    store.finish_run(run_id, "partial" if stats["failed"] or stats["skipped"] else "ok", summary)
    print(f"Chi tiết GDT: {len(rows)} HĐ → bảng tổng hợp (lưu tổng theo thuế suất) {stats['summary']}, "
          f"HĐ thường (đã lưu dòng hàng, tải lại XML) {stats['full_requeued']}, "
          f"Thuế không có XML (đã lưu dòng hàng + PDF Thuế) {stats['no_xml']}, không lưu {stats['not_saved']}, "
          f"lỗi {stats['failed']}, bỏ qua {stats['skipped']}")
    return 0 if not stats["failed"] and not stats["skipped"] else 1


def cmd_related_status(store, args) -> int:
    """HĐ gốc đã có HĐ thay thế / điều chỉnh (TTHDLQuan) mà vẫn "gốc" → Bị thay thế / Bị điều chỉnh (UI Spec v1.2 §3.15)."""
    rows = store.related_originals(apply=args.apply)
    by = Counter("Bị thay thế" if r["new_tthai"] == 4 else "Bị điều chỉnh" for r in rows)
    print(f"HĐ gốc cần đổi trạng thái: {len(rows)} ({', '.join(f'{k} {v}' for k, v in by.items()) or '0'})"
          + ("" if args.apply else " — chạy thử, chưa ghi (thêm --apply)"))
    for r in rows[:20]:
        print(f"  {r['company_mst']} {r['khhdon']}-{r['shdon']} → {r['new_tthai']}")
    return 0


def cmd_set_provider(store, args) -> int:
    n = store.set_provider_source(args.mst_tcgp, args.source_id, args.name)
    if args.source_id and args.source_id not in pdf_providers.available():
        print(f"⚠ source_id {args.source_id!r} chưa có adapter trong pdf_providers "
              f"(hiện có: {pdf_providers.available() or 'chưa có'})")
    print(f"Đã gắn {args.mst_tcgp} → {args.source_id}; {n} HĐ quay lại hàng đợi PDF")
    return 0


def cmd_add_company(store, args) -> int:
    if not job_policy.is_valid_mst(args.mst):
        print(f"MST không hợp lệ: {args.mst!r} (dạng 0123456789 hoặc 0123456789-001)")
        return 1
    store.upsert_company(args.mst, args.username or args.mst, args.name)
    print(f"Đã thêm công ty {args.mst} (đăng nhập GDT bằng {args.username or args.mst})")
    return 0


def cmd_init_db(store, args) -> int:
    store.init_schema()
    print("Đã tạo/cập nhật schema")
    return 0


def _setup_logging() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    log_dir = output_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(log_dir / f"invoice_job_{today_vn():%Y-%m}.log", encoding="utf-8")
    fh.setFormatter(fmt)
    handlers = [fh]
    if sys.stdout is not None:          # pythonw (Task Scheduler) không có console
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        handlers.append(sh)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers[:] = handlers


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Job lấy hóa đơn GDT (XML) + PDF bản gốc")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init-db", help="tạo/cập nhật schema")

    p = sub.add_parser("add-company", help="thêm/sửa công ty")
    p.add_argument("--mst", required=True)
    p.add_argument("--username", help="tài khoản GDT (mặc định = MST), vd 1201496252-U002")
    p.add_argument("--name")

    p = sub.add_parser("tick", help="1 lượt chạy (Task Scheduler gọi)")
    p.add_argument("--company", help="chỉ chạy cho 1 MST")
    p.add_argument("--xml-limit", type=int, default=DEFAULT_XML_LIMIT)
    p.add_argument("--pdf-limit", type=int, default=DEFAULT_PDF_LIMIT)

    p = sub.add_parser("xml", help="chỉ phần GDT: đồng bộ danh sách + tải XML (không mail, không PDF)")
    p.add_argument("--company", help="chỉ chạy cho 1 MST")
    p.add_argument("--limit", type=int, default=DEFAULT_XML_LIMIT, help="số XML tối đa mỗi công ty")

    p = sub.add_parser("pdf", help="chỉ tải PDF đang chờ (không đăng nhập GDT)")
    p.add_argument("--company", help="chỉ chạy cho 1 MST")
    p.add_argument("--limit", type=int, default=DEFAULT_PDF_LIMIT, help="số HĐ tối đa mỗi công ty")

    p = sub.add_parser("mail", help="đọc mail hóa đơn (XML/PDF đính kèm, link tra cứu) — chỉ đọc")
    p.add_argument("--days", type=int, help="số ngày gần nhất (mặc định INVOICE_MAIL_DAYS hoặc 7)")
    p.add_argument("--limit", type=int, help="xử lý tối đa N mail mới")

    p = sub.add_parser("sweep", help="quét lại danh sách cả tháng (mặc định tháng trước)")
    p.add_argument("--month", help="yyyy-mm")
    p.add_argument("--company")

    sub.add_parser("status", help="tình trạng hộp chờ")

    p = sub.add_parser("sync-lists", help="chỉ lấy danh sách GDT → HĐ mới vào hộp chờ (3 lần/ngày)")
    p.add_argument("--company", help="chỉ chạy cho 1 MST")

    p = sub.add_parser("worker", help="rút hộp chờ liên tục, xoay vòng qua các công ty")
    p.add_argument("--type", required=True, choices=["xml", "pdf"])
    p.add_argument("--per-company", type=int, default=WORKER_PER_COMPANY,
                   help="số HĐ tối đa mỗi công ty mỗi mẻ")
    p.add_argument("--batch", type=int, default=WORKER_BATCH, help="tổng số HĐ tối đa mỗi mẻ")
    p.add_argument("--idle", type=float, default=WORKER_IDLE_SECONDS,
                   help="hộp chờ rỗng thì ngủ bao nhiêu giây")
    p.add_argument("--once", action="store_true", help="hộp chờ rỗng thì thoát (chạy thử)")

    p = sub.add_parser("requeue", help="đưa task dead/no_source về hàng đợi")
    p.add_argument("--status", required=True, choices=["dead", "no_source"])
    p.add_argument("--type", choices=["xml", "pdf"])
    p.add_argument("--mst-tcgp")

    sub.add_parser("login-blocks", help="tài khoản GDT đang bị chặn đăng nhập (Thuế báo sai mật khẩu / khóa)")
    p = sub.add_parser("unblock-login", help="bỏ chặn đăng nhập GDT (sau khi Thuế mở khóa mà không đổi mật khẩu)")
    p.add_argument("--username")
    p.add_argument("--mst")

    p = sub.add_parser("gdt-pdf", help="dựng bù PDF của Thuế (bản tạm) từ ZIP đã lưu, không gọi GDT")
    p.add_argument("--company", help="chỉ 1 MST")
    p.add_argument("--limit", type=int)
    p.add_argument("--all", action="store_true", help="cả HĐ đã có PDF gốc NCC")
    p.add_argument("--redo", action="store_true", help="dựng lại cả bản đã có (sau khi đổi cách dựng)")
    p.add_argument("--detail", action="store_true",
                   help="HĐ không có XML: dựng từ chi tiết GDT đã lưu (sau gdt-detail), không cần ZIP")

    p = sub.add_parser("gdt-detail", help="xem chi tiết trên GDT cho HĐ Thuế không có XML (bảng tổng hợp / export-xml 500) + dựng PDF Thuế")
    p.add_argument("--company", help="chỉ 1 MST")
    p.add_argument("--limit", type=int)
    p.add_argument("--redo", action="store_true", help="xem lại cả HĐ đã xem")

    p = sub.add_parser("related-status", help="HĐ gốc đã bị thay thế / điều chỉnh (theo XML) → đổi trạng thái")
    p.add_argument("--apply", action="store_true", help="ghi thật (mặc định chạy thử)")

    p = sub.add_parser("clean-temp", help="xóa ZIP gốc trong temp/ của HĐ đã dựng xong PDF Thuế")
    p.add_argument("--company", help="chỉ 1 MST")
    p.add_argument("--apply", action="store_true", help="xóa thật (mặc định chỉ thống kê)")
    p.add_argument("--all", action="store_true",
                   help="xóa cả ZIP của HĐ chưa có PDF Thuế nhưng đã có PDF gốc (mất khả năng dựng bản Thuế)")

    p = sub.add_parser("set-provider", help="gắn adapter PDF cho 1 đơn vị cung cấp HĐĐT")
    p.add_argument("--mst-tcgp", required=True)
    p.add_argument("--source-id", required=True)
    p.add_argument("--name")

    args = ap.parse_args(argv)
    _setup_logging()

    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        log.error("Thiếu DATABASE_URL (đặt trong biến môi trường hoặc file .env ở thư mục gốc)")
        return 2

    store = InvoiceStore(dsn)
    try:
        return {
            "init-db": cmd_init_db, "add-company": cmd_add_company, "tick": cmd_tick,
            "xml": cmd_xml, "pdf": cmd_pdf, "mail": cmd_mail, "sweep": cmd_sweep, "status": cmd_status, "requeue": cmd_requeue,
            "set-provider": cmd_set_provider, "sync-lists": cmd_sync_lists, "worker": cmd_worker,
            "login-blocks": cmd_login_blocks, "unblock-login": cmd_unblock_login, "gdt-pdf": cmd_gdt_pdf, "gdt-detail": cmd_gdt_detail, "related-status": cmd_related_status,
            "clean-temp": cmd_clean_temp,
        }[args.cmd](store, args)
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
