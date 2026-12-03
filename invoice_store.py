# invoice_store.py
"""
Lớp truy cập PostgreSQL cho job lấy hóa đơn (schema: db/schema.sql).

Hộp chờ = bảng tasks. Lấy việc bằng FOR UPDATE SKIP LOCKED, nên 2 tiến trình
không bao giờ nhận cùng 1 task. Mỗi bước "xong" (ghi XML/PDF + đánh dấu task done
+ tạo task kế tiếp) nằm trong 1 transaction: trạng thái luôn khớp dữ liệu.

Dùng:
    store = InvoiceStore(os.environ["DATABASE_URL"])
    if store.try_lock(): ...
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg2
from psycopg2.extras import Json, RealDictCursor

import job_policy

# Khóa advisory toàn cục: chỉ 1 lượt chạy job tại 1 thời điểm.
_JOB_LOCK_KEY = 7311002
# sync-lists không chạy chồng chính nó, nhưng không chặn tick/worker.
SYNC_LOCK_KEY = 7311003
# Khóa đăng nhập theo công ty (dạng 2 khóa: lớp này + hashtext(MST)).
_LOGIN_LOCK_CLASS = 7311004

_SCHEMA_SQL = Path(__file__).resolve().parent / "db" / "schema.sql"


def is_connection_error(exc: BaseException | None) -> bool:
    """Lỗi do mất kết nối PostgreSQL (máy chủ DB khởi động lại, rớt mạng), không phải lỗi câu lệnh.

    InterfaceError = kết nối đã đóng; OperationalError không có SQLSTATE = rớt giữa chừng
    ("server closed the connection unexpectedly") hoặc không nối được; SQLSTATE 08xxx / 57P0x =
    lỗi kết nối / máy chủ đang tắt. Xét cả chuỗi `__cause__`/`__context__`: lỗi DB có thể bị
    bọc trong lỗi khác. Hủy câu lệnh (57014), deadlock... không tính.
    """
    seen = 0
    while exc is not None and seen < 6:
        if isinstance(exc, psycopg2.InterfaceError):
            return True
        if isinstance(exc, psycopg2.OperationalError):
            code = getattr(exc, "pgcode", None)
            if code is None or code.startswith(("08", "57P")):
                return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False


class InvoiceStore:
    lock_key = _JOB_LOCK_KEY

    def __init__(self, dsn: str, schema: str | None = None):
        if schema and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema):
            raise ValueError(f"Tên schema không hợp lệ: {schema!r}")
        self._dsn = dsn
        self._schema = schema
        self.conn = None
        self._connect()

    def _connect(self) -> None:
        self.conn = psycopg2.connect(self._dsn)
        self.conn.autocommit = False
        if self._schema:
            with self._tx() as cur:
                cur.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
                cur.execute(f"SET search_path TO {self._schema}")

    def reconnect(self) -> None:
        """Bỏ kết nối cũ (đã chết), mở kết nối mới. Lỗi nối → ném lên để người gọi thử lại.

        Khóa advisory giữ trên kết nối cũ đã mất theo kết nối đó; ai cần khóa thì lấy lại.
        """
        old, self.conn = self.conn, None
        if old is not None:
            try:
                old.close()
            except Exception:  # noqa: BLE001 — kết nối đã chết, đóng lỗi cũng không sao
                pass
        self._connect()

    def connection_lost(self, exc: BaseException | None) -> bool:
        return is_connection_error(exc)

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()

    @contextmanager
    def _tx(self):
        """1 transaction: commit khi xong, rollback khi lỗi."""
        with self.conn:
            with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
                yield cur

    # ------------------------------------------------------------------
    # Schema + khóa chạy
    # ------------------------------------------------------------------
    def init_schema(self, sql_path: Path = _SCHEMA_SQL) -> None:
        with self._tx() as cur:
            cur.execute(Path(sql_path).read_text(encoding="utf-8"))

    def try_lock(self, key: int | None = None) -> bool:
        """False nếu đang có lượt chạy khác (khóa giữ đến khi unlock/đóng kết nối).

        Mặc định là khóa của `tick`/`xml`/`pdf`/`sweep`. `sync-lists` dùng khóa riêng
        (`SYNC_LOCK_KEY`) để không chạy chồng chính nó mà vẫn không chặn worker.
        """
        with self._tx() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s) AS ok", (key or self.lock_key,))
            return cur.fetchone()["ok"]

    def unlock(self, key: int | None = None) -> None:
        with self._tx() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (key or self.lock_key,))

    @contextmanager
    def login_lock(self, mst: str):
        """Khóa đăng nhập GDT của 1 công ty, giữa các worker.

        Nhiều worker cùng gặp token hết hạn sẽ cùng đăng nhập lại: tốn captcha, và
        phiên mới có thể đá phiên cũ khiến các worker đá nhau mãi. Chỉ giữ vài giây
        quanh bước đăng nhập; tải XML/PDF không khóa gì.
        """
        with self._tx() as cur:
            cur.execute("SELECT pg_advisory_lock(%s, hashtext(%s))", (_LOGIN_LOCK_CLASS, mst))
        try:
            yield
        finally:
            with self._tx() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s, hashtext(%s))", (_LOGIN_LOCK_CLASS, mst))

    # ------------------------------------------------------------------
    # Công ty
    # ------------------------------------------------------------------
    def upsert_company(self, mst: str, username: str, name: str | None = None) -> None:
        with self._tx() as cur:
            cur.execute("""
                INSERT INTO companies (company_mst, gdt_username, name)
                VALUES (%s, %s, %s)
                ON CONFLICT (company_mst) DO UPDATE
                   SET gdt_username = EXCLUDED.gdt_username,
                       name = COALESCE(EXCLUDED.name, companies.name),
                       active = true
            """, (mst, username, name))

    def active_companies(self) -> list:
        with self._tx() as cur:
            cur.execute("SELECT * FROM companies WHERE active ORDER BY company_mst")
            return cur.fetchall()

    # ------------------------------------------------------------------
    # Cache JWT
    # ------------------------------------------------------------------
    def get_token(self, mst: str, min_ttl_seconds: int = 600) -> str | None:
        """Token còn hạn ít nhất min_ttl_seconds và chưa bị đánh dấu hỏng."""
        with self._tx() as cur:
            cur.execute("""
                SELECT token FROM gdt_sessions
                 WHERE company_mst = %s AND invalidated_at IS NULL
                   AND expires_at > now() + %s * interval '1 second'
            """, (mst, min_ttl_seconds))
            row = cur.fetchone()
            return row["token"] if row else None

    def save_token(self, mst: str, token: str, expires_at: datetime) -> None:
        with self._tx() as cur:
            cur.execute("""
                INSERT INTO gdt_sessions (company_mst, token, expires_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (company_mst) DO UPDATE
                   SET token = EXCLUDED.token, expires_at = EXCLUDED.expires_at,
                       obtained_at = now(), invalidated_at = NULL
            """, (mst, token, expires_at))

    def invalidate_token(self, mst: str) -> None:
        with self._tx() as cur:
            cur.execute("UPDATE gdt_sessions SET invalidated_at = now() WHERE company_mst = %s",
                        (mst,))

    # ------------------------------------------------------------------
    # Mốc đồng bộ
    # ------------------------------------------------------------------
    def get_cursor(self, mst: str, sub_type: str) -> date | None:
        with self._tx() as cur:
            cur.execute("SELECT synced_to FROM sync_cursors WHERE company_mst=%s AND sub_type=%s",
                        (mst, sub_type))
            row = cur.fetchone()
            return row["synced_to"] if row else None

    def set_cursor(self, mst: str, sub_type: str, synced_to: date) -> None:
        """Chỉ tiến lên, không bao giờ lùi."""
        with self._tx() as cur:
            cur.execute("""
                INSERT INTO sync_cursors (company_mst, sub_type, synced_to)
                VALUES (%s, %s, %s)
                ON CONFLICT (company_mst, sub_type) DO UPDATE
                   SET synced_to = GREATEST(sync_cursors.synced_to, EXCLUDED.synced_to),
                       updated_at = now()
            """, (mst, sub_type, synced_to))

    # ------------------------------------------------------------------
    # Hóa đơn
    # ------------------------------------------------------------------
    def upsert_invoices(self, rows: list) -> int:
        """
        Thêm HĐ mới (đã normalize). HĐ đã có → bỏ qua (không lấy lại).
        Mỗi HĐ mới được tạo 1 task XML. Trả về số HĐ mới.
        """
        new = 0
        with self._tx() as cur:
            for v in rows:
                cur.execute("""
                    INSERT INTO invoices (company_mst, direction, sub_type, loai_hd,
                        nbmst, nbten, nmmst, nmten, khmshdon, khhdon, shdon, ngay_lap,
                        tien_chua_thue, tien_thue, tong_tien, tthai, hthdon, list_raw)
                    VALUES (%(company_mst)s, %(direction)s, %(sub_type)s, %(loai_hd)s,
                        %(nbmst)s, %(nbten)s, %(nmmst)s, %(nmten)s, %(khmshdon)s, %(khhdon)s,
                        %(shdon)s, %(ngay_lap)s, %(tien_chua_thue)s, %(tien_thue)s,
                        %(tong_tien)s, %(tthai)s, %(hthdon)s, %(list_raw)s)
                    ON CONFLICT (company_mst, nbmst, khmshdon, khhdon, shdon) DO NOTHING
                    RETURNING id
                """, {**v, "hthdon": v.get("hthdon"), "list_raw": Json(v["list_raw"])})
                row = cur.fetchone()
                if row:
                    if job_policy.summary_only(v):
                        # Thuế chỉ có dữ liệu tổng hợp → không tải XML (luôn 500). Nằm chờ nguồn
                        # khác (email / file người dùng); phần đầu HĐ đã có trong invoices.
                        cur.execute("""
                            INSERT INTO tasks (invoice_id, task_type, status, error_kind, last_error)
                            VALUES (%s, 'xml', 'no_source', 'summary_only',
                                    'HĐ gửi Thuế theo bảng tổng hợp (hthdon=2): Thuế không có XML')
                            ON CONFLICT (invoice_id, task_type) DO NOTHING
                        """, (row["id"],))
                    else:
                        cur.execute("""
                            INSERT INTO tasks (invoice_id, task_type) VALUES (%s, 'xml')
                            ON CONFLICT (invoice_id, task_type) DO NOTHING
                        """, (row["id"],))
                    new += 1
        return new

    # ------------------------------------------------------------------
    # Hộp chờ
    # ------------------------------------------------------------------
    def reclaim_stale(self, minutes: int = 60) -> int:
        """Task 'running' quá lâu (lượt trước bị kill) → trả về 'pending'."""
        with self._tx() as cur:
            cur.execute("""
                UPDATE tasks SET status='pending', locked_at=NULL, updated_at=now()
                 WHERE status='running' AND locked_at < now() - %s * interval '1 minute'
            """, (minutes,))
            return cur.rowcount

    def claim_tasks(self, task_type: str, company_mst: str, limit: int) -> list:
        """
        Nhận tối đa `limit` task đã đến hạn (cũ trước) → status 'running'.
        Trả về list dict: thông tin HĐ + task_id/attempts + (PDF) dữ liệu tra cứu từ XML.
        """
        with self._tx() as cur:
            cur.execute("""
                UPDATE tasks t SET status='running', locked_at=now(), updated_at=now()
                 WHERE t.id IN (
                       SELECT t2.id FROM tasks t2
                         JOIN invoices i2 ON i2.id = t2.invoice_id
                        WHERE t2.task_type = %s AND t2.status = 'pending'
                          AND t2.next_run_at <= now() AND i2.company_mst = %s
                        ORDER BY t2.next_run_at, t2.id
                        LIMIT %s
                        FOR UPDATE OF t2 SKIP LOCKED)
             RETURNING t.id AS task_id, t.invoice_id, t.attempts, t.next_run_at
            """, (task_type, company_mst, limit))
            claimed = cur.fetchall()
            rows = self._claimed_rows(cur, claimed)
        return sorted(rows, key=lambda r: (r["_next_run_at"], r["task_id"]))

    def claim_round_robin(self, task_type: str, per_company: int, limit: int,
                          exclude_msts=()) -> list:
        """
        Nhận việc cho worker, xoay vòng qua các công ty: mỗi công ty tối đa
        `per_company` task đến hạn (cũ trước), tổng tối đa `limit`. Công ty có 10.000 HĐ
        trong hộp chờ không chặn công ty chỉ có 30 HĐ — cả hai đều có phần trong mỗi mẻ.
        `exclude_msts`: công ty đang tạm nghỉ (không đăng nhập được, GDT lỗi liên tiếp).

        Kết quả xếp theo công ty rồi theo thứ tự đến hạn.
        """
        with self._tx() as cur:
            # FOR UPDATE không đi chung được với window function → chọn ứng viên trước,
            # khóa sau. status='pending' lặp lại ở bước khóa để bỏ task mà worker khác
            # vừa nhận giữa hai bước (READ COMMITTED kiểm lại điều kiện sau khi khóa).
            cur.execute("""
                WITH ranked AS (
                    SELECT t.id,
                           row_number() OVER (PARTITION BY i.company_mst
                                              ORDER BY t.next_run_at, t.id) AS rn
                      FROM tasks t JOIN invoices i ON i.id = t.invoice_id
                     WHERE t.task_type = %s AND t.status = 'pending'
                       AND t.next_run_at <= now()
                       AND NOT (i.company_mst = ANY(%s))
                ), picked AS (
                    SELECT t.id FROM tasks t
                     WHERE t.id IN (SELECT id FROM ranked WHERE rn <= %s)
                       AND t.status = 'pending'
                     ORDER BY t.id
                     LIMIT %s
                     FOR UPDATE SKIP LOCKED
                )
                UPDATE tasks t SET status='running', locked_at=now(), updated_at=now()
                  FROM picked WHERE t.id = picked.id
             RETURNING t.id AS task_id, t.invoice_id, t.attempts, t.next_run_at
            """, (task_type, list(exclude_msts), per_company, limit))
            claimed = cur.fetchall()
            rows = self._claimed_rows(cur, claimed)
        return sorted(rows, key=lambda r: (r["company_mst"], r["_next_run_at"], r["task_id"]))

    @staticmethod
    def _claimed_rows(cur, claimed: list) -> list:
        """Task vừa nhận → dict: thông tin HĐ + task_id/attempts + (PDF) dữ liệu tra cứu từ XML."""
        if not claimed:
            return []
        cur.execute("""
            SELECT i.*, x.mst_tcgp, x.ma_tra_cuu, x.lookup_url,
                   x.parsed -> 'tt_khac' AS tt_khac, x.parsed ->> 'ma_cqt' AS ma_cqt,
                   x.parsed ->> 'dlhdon_id' AS dlhdon_id, x.xml_path,
                   p.source_id
              FROM invoices i
              LEFT JOIN invoice_xml x ON x.invoice_id = i.id
              LEFT JOIN einvoice_providers p ON p.mst_tcgp = x.mst_tcgp
             WHERE i.id = ANY(%s)
        """, ([c["invoice_id"] for c in claimed],))
        info = {r["id"]: r for r in cur.fetchall()}
        out = []
        for c in claimed:
            row = dict(info[c["invoice_id"]])
            row.update(task_id=c["task_id"], attempts=c["attempts"], _next_run_at=c["next_run_at"])
            out.append(row)
        return out

    def release_tasks(self, task_ids: list, delay_minutes: int = 0) -> None:
        """Trả task về 'pending' KHÔNG tính lần thử (dừng sớm, lỗi đăng nhập...).

        `delay_minutes`: hẹn lại sau chừng ấy phút. Worker cần cái này — trả về ngay thì
        mẻ sau lại nhận đúng những task đó (site NCC vẫn đang lỗi) và quay vòng vô ích.
        """
        if not task_ids:
            return
        with self._tx() as cur:
            cur.execute("""
                UPDATE tasks SET status='pending', locked_at=NULL, updated_at=now(),
                       next_run_at = CASE WHEN %(d)s > 0
                                          THEN GREATEST(next_run_at, now() + %(d)s * interval '1 minute')
                                          ELSE next_run_at END
                 WHERE id = ANY(%(ids)s) AND status='running'
            """, {"d": delay_minutes, "ids": list(task_ids)})

    def fail_task(self, task: dict, kind: str, error: str, run_id: int | None) -> str:
        """Ghi 1 lần thất bại, tính lần thử lại theo job_policy. Trả về status mới."""
        attempts = task["attempts"] + 1
        status, next_at = job_policy.next_retry(kind, attempts, datetime.now(timezone.utc))
        with self._tx() as cur:
            cur.execute("""
                UPDATE tasks SET status=%s, attempts=%s,
                       next_run_at=COALESCE(%s, next_run_at),
                       error_kind=%s, last_error=%s, locked_at=NULL, updated_at=now()
                 WHERE id=%s
            """, (status, attempts, next_at, kind, error[:2000], task["task_id"]))
            self._log_attempt(cur, task["task_id"], run_id, False, kind, error)
        return status

    def mark_no_source(self, task: dict, reason: str, run_id: int | None,
                       kind: str = "no_source") -> None:
        """
        Task chưa thể làm → nằm chờ, không tốn lượt thử. kind:
          no_source     PDF: chưa có adapter cho đơn vị cung cấp HĐĐT (tự chạy lại khi có adapter)
          no_portal     PDF: có adapter nhưng chưa biết cổng tra cứu của người bán (chạy lại thủ công)
          summary_only  XML: Thuế không có XML (HĐ gửi theo bảng tổng hợp) → chờ XML từ mail
        """
        with self._tx() as cur:
            cur.execute("""
                UPDATE tasks SET status='no_source', error_kind=%s, last_error=%s,
                       locked_at=NULL, updated_at=now()
                 WHERE id=%s
            """, (kind, reason, task["task_id"]))
            self._log_attempt(cur, task["task_id"], run_id, False, kind, reason)

    def complete_xml(self, task: dict, run_id: int | None, xml_path: str, sha256: str,
                     parsed: dict, partner: dict | None) -> None:
        """
        1 transaction: lưu XML đã parse + upsert NCC/đối tác + đơn vị cung cấp HĐĐT
        + task XML done + tạo task PDF.
        """
        with self._tx() as cur:
            self._save_xml(cur, task["id"], xml_path, sha256, parsed, partner, "xml")
            self._mark_done(cur, task, run_id)
            cur.execute("""
                INSERT INTO tasks (invoice_id, task_type) VALUES (%s, 'pdf')
                ON CONFLICT (invoice_id, task_type) DO NOTHING
            """, (task["id"],))

    def save_gdt_detail(self, invoice_id: int, header: dict, items: list, hthdon: int | None) -> bool:
        """
        Chi tiết HĐ từ API "Xem hóa đơn" của GDT (gdt_detail.py) cho HĐ chưa có XML: phần đầu trộn vào
        `list_raw` (không ghi đè giá trị đang có), `hthdon` điền khi còn trống, dòng hàng nguon='gdt_detail'.
        HĐ đã có XML / dòng hàng từ nguồn khác → False, không đụng gì.
        """
        with self._tx() as cur:
            cur.execute("""
                SELECT EXISTS (SELECT 1 FROM invoice_xml WHERE invoice_id=%(id)s)
                    OR EXISTS (SELECT 1 FROM invoice_details WHERE invoice_id=%(id)s AND nguon <> 'gdt_detail')
                    AS has_xml
            """, {"id": invoice_id})
            if cur.fetchone()["has_xml"]:
                return False
            cur.execute("""
                UPDATE invoices SET list_raw = %s::jsonb || COALESCE(list_raw, '{}'::jsonb)
                                               || jsonb_build_object('_gdt_detail_at', %s::text),
                                    hthdon = COALESCE(hthdon, %s)
                 WHERE id=%s
            """, (Json(header), header.get("_gdt_detail_at"), hthdon, invoice_id))
            self.replace_details(cur, invoice_id, items, "gdt_detail")
        return True

    # Task XML (alias t) đã hết cách lấy XML từ Thuế → được dùng chi tiết GDT làm cách cuối cùng
    XML_EXHAUSTED_SQL = ("((t.status = 'no_source' AND t.error_kind = 'summary_only')"
                         " OR (t.status = 'dead' AND t.error_kind IN ('not_ready', 'no_record')))")

    def set_detail_pdf(self, invoice_id: int, pdf_path: str) -> None:
        """PDF "bản của Thuế" dựng từ chi tiết GDT cho HĐ không có XML (gdt_detail_view)."""
        with self._tx() as cur:
            cur.execute("UPDATE invoices SET gdt_pdf_path=%s WHERE id=%s", (pdf_path, invoice_id))

    def detail_view_data(self, invoice_id: int) -> tuple[dict, list[dict]] | None:
        """Phần đầu (invoices + list_raw) + dòng hàng `gdt_detail` để dựng PDF; None khi HĐ đã có XML."""
        with self._tx() as cur:
            cur.execute("""
                SELECT i.*, EXISTS (SELECT 1 FROM invoice_xml x WHERE x.invoice_id = i.id) AS has_xml
                  FROM invoices i WHERE i.id = %s
            """, (invoice_id,))
            row = cur.fetchone()
            if not row or row["has_xml"]:
                return None
            cur.execute("""
                SELECT stt, tinh_chat, ma_hhdv, ten_hhdv, don_vi_tinh, so_luong, don_gia, tl_ck, st_ck,
                       thanh_tien, thue_suat, tien_thue
                  FROM invoice_details WHERE invoice_id = %s AND nguon = 'gdt_detail' ORDER BY line_no
            """, (invoice_id,))
            lines = [dict(r) for r in cur.fetchall()]
        inv = dict(row.get("list_raw") or {})
        for k in ("company_mst", "nbmst", "nbten", "nmmst", "nmten", "khmshdon", "khhdon", "shdon",
                  "ngay_lap", "hthdon"):
            if row.get(k) is not None:
                inv[k] = row[k]
        for col, key in (("tien_chua_thue", "tgtcthue"), ("tien_thue", "tgtthue"), ("tong_tien", "tgtttbso")):
            if inv.get(key) in (None, "") and row.get(col) is not None:
                inv[key] = row[col]
        return inv, lines

    def detail_pdf_candidates(self, company_mst: str | None = None, limit: int | None = None,
                              redo: bool = False) -> list[dict]:
        """
        HĐ không có XML, đã xem chi tiết GDT (`_gdt_detail_at`), chưa có PDF dựng từ chi tiết — chỉ khi đã hết
        cách lấy XML từ Thuế (cách cuối cùng): task XML `summary_only` (bảng tổng hợp) hoặc `dead` vì 500
        (`not_ready` hết lượt / `no_record` không tồn tại hồ sơ gốc). HĐ còn đang chờ tải lại XML thì không.
        """
        sql = f"""
            SELECT i.id, i.company_mst, i.nbmst, i.khmshdon, i.khhdon, i.shdon, i.ngay_lap
              FROM invoices i
             WHERE COALESCE(i.list_raw, '{{}}'::jsonb) ? '_gdt_detail_at'
               AND NOT EXISTS (SELECT 1 FROM invoice_xml x WHERE x.invoice_id = i.id)
               AND EXISTS (SELECT 1 FROM tasks t WHERE t.invoice_id = i.id AND t.task_type = 'xml'
                            AND {self.XML_EXHAUSTED_SQL})
               AND (%s OR i.gdt_pdf_path IS NULL)
        """
        params: list = [redo]
        if company_mst:
            sql += " AND i.company_mst = %s"
            params.append(company_mst)
        sql += " ORDER BY i.ngay_lap DESC NULLS LAST, i.id DESC"
        if limit:
            sql += " LIMIT %s"
            params.append(limit)
        with self._tx() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def gdt_detail_candidates(self, company_mst: str | None = None, limit: int | None = None,
                              redo: bool = False) -> list[dict]:
        """
        HĐ Thuế không có XML chưa xem chi tiết GDT (`list_raw._gdt_detail_at`), đã hết cách lấy XML: task XML
        `summary_only` (bảng tổng hợp) hoặc `dead` vì 500 (`not_ready` hết lượt, `no_record` không tồn tại hồ sơ
        gốc). HĐ còn đang chờ tải lại XML thì chưa. Trừ HĐ máy tính tiền (sco-query cần captcha, chưa làm).
        """
        sql = f"""
            SELECT i.*, t.id AS task_id, t.attempts, t.status AS task_status, t.error_kind AS task_error_kind
              FROM tasks t
              JOIN invoices i ON i.id = t.invoice_id
              JOIN companies c ON c.company_mst = i.company_mst AND c.active
             WHERE t.task_type='xml'
               AND {self.XML_EXHAUSTED_SQL}
               AND i.sub_type NOT LIKE '%%-mtt'
               AND NOT EXISTS (SELECT 1 FROM invoice_xml x WHERE x.invoice_id = i.id)
               AND (%s OR NOT (COALESCE(i.list_raw, '{{}}'::jsonb) ? '_gdt_detail_at'))
        """
        params: list = [redo]
        if company_mst:
            sql += " AND i.company_mst = %s"
            params.append(company_mst)
        sql += " ORDER BY i.company_mst, i.ngay_lap DESC NULLS LAST, i.id DESC"
        if limit:
            sql += " LIMIT %s"
            params.append(limit)
        with self._tx() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def set_gdt_pdf(self, invoice_id: int, pdf_path: str) -> None:
        """PDF "bản của Thuế" (gdt_pdf.py) cho HĐ đã có XML."""
        with self._tx() as cur:
            cur.execute("UPDATE invoice_xml SET gdt_pdf_path=%s WHERE invoice_id=%s", (pdf_path, invoice_id))

    def gdt_pdf_candidates(self, company_mst: str | None = None, limit: int | None = None,
                           include_with_pdf: bool = False, redo: bool = False) -> list[dict]:
        """HĐ có XML từ Thuế mà chưa có bản PDF của Thuế (mặc định: chỉ HĐ chưa có PDF gốc NCC).
        `redo`: cả HĐ đã có bản PDF của Thuế (dựng lại sau khi đổi cách dựng)."""
        sql = """
            SELECT i.id, i.company_mst, i.nbmst, i.khmshdon, i.khhdon, i.shdon, i.ngay_lap
              FROM invoices i
              JOIN invoice_xml x ON x.invoice_id = i.id
             WHERE (%s OR x.gdt_pdf_path IS NULL)
        """
        params: list = [redo]
        if not include_with_pdf:
            sql += " AND NOT EXISTS (SELECT 1 FROM invoice_pdf p WHERE p.invoice_id = i.id)"
        if company_mst:
            sql += " AND i.company_mst = %s"
            params.append(company_mst)
        sql += " ORDER BY i.ngay_lap DESC NULLS LAST, i.id DESC"
        if limit:
            sql += " LIMIT %s"
            params.append(limit)
        with self._tx() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def temp_zip_candidates(self, company_mst: str | None = None,
                            include_without_gdt: bool = False) -> list[dict]:
        """
        HĐ có ZIP trong temp/ mà `clean-temp` được phép xóa.

        Mặc định: chỉ HĐ đã dựng xong PDF Thuế (`gdt_pdf_path`). `include_without_gdt`: thêm HĐ
        chưa có PDF Thuế nhưng **đã có PDF gốc** (NCC/mail/upload) — xóa được, đổi lại không dựng
        lại được "bản Thuế" từ ZIP nữa.
        """
        sql = """
            SELECT i.id, i.company_mst, i.nbmst, i.khmshdon, i.khhdon, i.shdon, i.ngay_lap,
                   x.gdt_pdf_path IS NOT NULL AS has_gdt_pdf
              FROM invoice_xml x JOIN invoices i ON i.id = x.invoice_id
              LEFT JOIN invoice_pdf p ON p.invoice_id = i.id
             WHERE x.xml_path IS NOT NULL
               AND (x.gdt_pdf_path IS NOT NULL OR (%s AND p.invoice_id IS NOT NULL))
        """
        params: list = [include_without_gdt]
        if company_mst:
            sql += " AND i.company_mst = %s"
            params.append(company_mst)
        sql += " ORDER BY i.ngay_lap DESC NULLS LAST, i.id DESC"
        with self._tx() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    @classmethod
    def _save_xml(cls, cur, invoice_id: int, xml_path: str, sha256: str, parsed: dict,
                  partner: dict | None, nguon: str) -> None:
        """invoice_xml + NCC/đối tác + đơn vị cung cấp HĐĐT + dòng hàng, trong transaction đang mở."""
        tc = parsed.get("thong_tin_chung") or {}
        mst_tcgp = (tc.get("mst_tcgp") or "").strip() or None
        if mst_tcgp and not job_policy.is_valid_mst(mst_tcgp):
            mst_tcgp = None
        if mst_tcgp:
            cur.execute("""
                INSERT INTO einvoice_providers (mst_tcgp) VALUES (%s)
                ON CONFLICT (mst_tcgp) DO NOTHING
            """, (mst_tcgp,))
        if partner and job_policy.is_valid_mst(partner.get("mst")):
            cur.execute("""
                INSERT INTO partners (mst, name, address, phone, email, bank_account, bank_name)
                VALUES (%(mst)s, %(ten)s, %(dia_chi)s, %(dien_thoai)s, %(email)s,
                        %(so_tk)s, %(ngan_hang)s)
                ON CONFLICT (mst) DO UPDATE SET
                    name         = COALESCE(NULLIF(EXCLUDED.name, ''), partners.name),
                    address      = COALESCE(NULLIF(EXCLUDED.address, ''), partners.address),
                    phone        = COALESCE(NULLIF(EXCLUDED.phone, ''), partners.phone),
                    email        = COALESCE(NULLIF(EXCLUDED.email, ''), partners.email),
                    bank_account = COALESCE(NULLIF(EXCLUDED.bank_account, ''), partners.bank_account),
                    bank_name    = COALESCE(NULLIF(EXCLUDED.bank_name, ''), partners.bank_name),
                    updated_at   = now()
            """, {k: (partner.get(k) or None) for k in
                  ("ten", "dia_chi", "dien_thoai", "email", "so_tk", "ngan_hang")}
                 | {"mst": partner["mst"].strip()})
        cur.execute("""
            INSERT INTO invoice_xml (invoice_id, xml_path, xml_sha256, mst_tcgp,
                                     ma_tra_cuu, lookup_url, parsed)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (invoice_id) DO UPDATE SET
                xml_path = EXCLUDED.xml_path, xml_sha256 = EXCLUDED.xml_sha256,
                mst_tcgp = EXCLUDED.mst_tcgp, ma_tra_cuu = EXCLUDED.ma_tra_cuu,
                lookup_url = EXCLUDED.lookup_url, parsed = EXCLUDED.parsed,
                fetched_at = now()
        """, (invoice_id, xml_path, sha256, mst_tcgp,
              parsed.get("ma_tra_cuu") or None, parsed.get("lookup_url") or None,
              Json(parsed)))
        cls.replace_details(cur, invoice_id, parsed.get("hang_hoa") or [], nguon)
        cls.mark_related_original(cur, invoice_id)

    def complete_pdf(self, task: dict, run_id: int | None, pdf_path: str, sha256: str,
                     source_id: str | None) -> None:
        with self._tx() as cur:
            cur.execute("""
                INSERT INTO invoice_pdf (invoice_id, pdf_path, pdf_sha256, source_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (invoice_id) DO UPDATE SET
                    pdf_path = EXCLUDED.pdf_path, pdf_sha256 = EXCLUDED.pdf_sha256,
                    source_id = EXCLUDED.source_id, fetched_at = now()
            """, (task["id"], pdf_path, sha256, source_id))
            self._mark_done(cur, task, run_id)

    # ------------------------------------------------------------------
    # Mail hóa đơn (lệnh `mail`)
    # ------------------------------------------------------------------
    def known_emails(self, mailbox: str, message_ids: list) -> set:
        if not message_ids:
            return set()
        with self._tx() as cur:
            # Cùng tài khoản (mailbox = "user/thư mục"): mail bị chuyển thư mục vẫn là đã xem.
            # Mail lỗi khi xử lý ('error') không tính là đã xem → lượt sau thử lại.
            cur.execute("""SELECT message_id FROM email_messages
                            WHERE split_part(mailbox, '/', 1) = split_part(%s, '/', 1)
                              AND message_id = ANY(%s) AND status <> 'error'""",
                        (mailbox, list(message_ids)))
            return {r["message_id"] for r in cur.fetchall()}

    def record_email(self, mailbox: str, message_id: str, is_invoice: bool, status: str,
                     stats: dict | None = None, subject: str | None = None,
                     from_addr: str | None = None, received_at=None) -> int:
        """Ghi/cập nhật 1 mail. Mail không phải HĐ: chỉ Message-ID (không lưu tiêu đề/người gửi)."""
        if not is_invoice:
            subject = from_addr = None
        with self._tx() as cur:
            cur.execute("""
                INSERT INTO email_messages (mailbox, message_id, received_at, subject, from_addr,
                                            is_invoice, status, stats)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (mailbox, message_id) DO UPDATE SET
                    status = EXCLUDED.status, stats = EXCLUDED.stats, processed_at = now()
                RETURNING id
            """, (mailbox, message_id, received_at, subject, from_addr, is_invoice, status,
                  Json(stats or {}, dumps=_json_dumps)))
            return cur.fetchone()["id"]

    def managed_msts(self) -> set:
        with self._tx() as cur:
            cur.execute("SELECT company_mst FROM companies")
            return {r["company_mst"] for r in cur.fetchall()}

    def invoices_between(self, company_mst: str, start: date, end: date) -> list:
        """HĐ của 1 công ty có ngày lập trong [start, end], kèm đã có XML/PDF chưa."""
        with self._tx() as cur:
            cur.execute("""
                SELECT i.*, (x.invoice_id IS NOT NULL) AS has_xml, (p.invoice_id IS NOT NULL) AS has_pdf
                  FROM invoices i
                  LEFT JOIN invoice_xml x ON x.invoice_id = i.id
                  LEFT JOIN invoice_pdf p ON p.invoice_id = i.id
                 WHERE i.company_mst = %s AND i.ngay_lap BETWEEN %s AND %s
                 ORDER BY i.ngay_lap, i.nbmst, i.khhdon, i.shdon
            """, (company_mst, start, end))
            return cur.fetchall()

    def find_invoices(self, nbmst: str, khmshdon, khhdon: str, shdon) -> list:
        """HĐ theo khóa (mọi công ty), kèm trạng thái XML/PDF đã có chưa."""
        with self._tx() as cur:
            cur.execute("""
                SELECT i.*, (x.invoice_id IS NOT NULL) AS has_xml, (p.invoice_id IS NOT NULL) AS has_pdf
                  FROM invoices i
                  LEFT JOIN invoice_xml x ON x.invoice_id = i.id
                  LEFT JOIN invoice_pdf p ON p.invoice_id = i.id
                 WHERE i.nbmst=%s AND i.khmshdon=%s AND i.khhdon=%s AND i.shdon=%s
            """, (nbmst, int(khmshdon), khhdon, int(shdon)))
            return cur.fetchall()

    def find_invoices_in_text(self, msts: list, text: str) -> list:
        """HĐ của các MST người bán `msts` mà ký hiệu + số HĐ đều xuất hiện trong `text` (PDF lẻ)."""
        if not msts:
            return []
        with self._tx() as cur:
            cur.execute("""
                SELECT i.*, (p.invoice_id IS NOT NULL) AS has_pdf
                  FROM invoices i LEFT JOIN invoice_pdf p ON p.invoice_id = i.id
                 WHERE i.nbmst = ANY(%s)
                   AND strpos(%s, i.khhdon) > 0 AND strpos(%s, i.shdon::text) > 0
            """, (list(msts), text, text))
            return cur.fetchall()

    def add_email_file(self, email_id: int, f: dict) -> int | None:
        """Ghi 1 file lấy từ mail; trùng (cùng mail + sha256) → None."""
        with self._tx() as cur:
            cur.execute("""
                INSERT INTO email_files (email_id, filename, kind, sha256, saved_path, nbmst, khmshdon,
                                         khhdon, shdon, nmmst, invoice_id, status, note)
                VALUES (%(email_id)s, %(filename)s, %(kind)s, %(sha256)s, %(saved_path)s, %(nbmst)s,
                        %(khmshdon)s, %(khhdon)s, %(shdon)s, %(nmmst)s, %(invoice_id)s, %(status)s,
                        %(note)s)
                ON CONFLICT (email_id, sha256) DO NOTHING
                RETURNING id
            """, {"nbmst": None, "khmshdon": None, "khhdon": None, "shdon": None, "nmmst": None,
                  "invoice_id": None, "note": None, **f, "email_id": email_id})
            row = cur.fetchone()
            return row["id"] if row else None

    def set_email_file(self, file_id: int, status: str, invoice_id: int | None = None,
                       note: str | None = None) -> None:
        with self._tx() as cur:
            cur.execute("""
                UPDATE email_files SET status=%s, invoice_id=COALESCE(%s, invoice_id),
                       note=COALESCE(%s, note) WHERE id=%s
            """, (status, invoice_id, note, file_id))

    def unmatched_email_files(self, mailboxes: list | None = None, exclude: list | None = None) -> list:
        """File mail chưa khớp. mailboxes: chỉ file của các tài khoản mail này (phần trước '/' của
        email_messages.mailbox) — hộp mail WeInvoice không được đụng file của hộp khác.
        exclude (khi mailboxes=None): bỏ file của các tài khoản này (hộp mail người dùng WeInvoice)."""
        with self._tx() as cur:
            if mailboxes is None and exclude:
                cur.execute("""
                    SELECT f.* FROM email_files f JOIN email_messages m ON m.id = f.email_id
                     WHERE f.status='unmatched' AND lower(split_part(m.mailbox, '/', 1)) <> ALL(%s::text[])
                     ORDER BY f.id
                """, ([a.lower() for a in exclude],))
            elif mailboxes is None:
                cur.execute("SELECT * FROM email_files WHERE status='unmatched' ORDER BY id")
            else:
                cur.execute("""
                    SELECT f.* FROM email_files f JOIN email_messages m ON m.id = f.email_id
                     WHERE f.status='unmatched' AND split_part(m.mailbox, '/', 1) = ANY(%s)
                     ORDER BY f.id
                """, (list(mailboxes),))
            return cur.fetchall()

    def add_email_links(self, email_id: int, links: list, invoice_id: int | None = None) -> int:
        n = 0
        with self._tx() as cur:
            for link in links:
                cur.execute("""
                    INSERT INTO email_links (email_id, url, host, code, invoice_id)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (email_id, url) DO NOTHING
                """, (email_id, link["url"], link["host"], link.get("code"), invoice_id))
                n += cur.rowcount
        return n

    def apply_email_xml(self, invoice_id: int, run_id: int | None, xml_path: str, sha256: str,
                        parsed: dict, partner: dict | None) -> bool:
        """
        XML lấy từ mail cho HĐ chưa có XML (vd hthdon=2: Thuế không có XML) → lưu như XML từ
        GDT với nguon='xml_email', task XML → done, tạo task PDF. HĐ đã có XML → False (XML
        của Thuế là bản chuẩn, không ghi đè).
        """
        with self._tx() as cur:
            cur.execute("SELECT 1 FROM invoice_xml WHERE invoice_id=%s FOR UPDATE", (invoice_id,))
            if cur.fetchone():
                return False
            self._save_xml(cur, invoice_id, xml_path, sha256, parsed, partner, "xml_email")
            self._finish_task(cur, invoice_id, "xml", run_id)
            cur.execute("""
                INSERT INTO tasks (invoice_id, task_type) VALUES (%s, 'pdf')
                ON CONFLICT (invoice_id, task_type) DO NOTHING
            """, (invoice_id,))
            return True

    def pending_email_links(self, max_attempts: int = 3, mailboxes: list | None = None,
                            exclude: list | None = None) -> list:
        """Link 'new' (chưa xử lý / lỗi chưa quá max_attempts lần), kèm tiêu đề + mã trong mail.
        mail_has_pdf: chính mail đó đã kèm PDF hóa đơn (không tính file bị loại not_ours/not_invoice).
        mailboxes: chỉ link trong mail của các tài khoản này (None = mọi hộp).
        exclude (khi mailboxes=None): bỏ link của các tài khoản này (hộp mail người dùng WeInvoice)."""
        with self._tx() as cur:
            cur.execute("""
                SELECT l.*, m.subject, m.stats -> 'codes' AS mail_codes,
                       m.stats -> 'seller_msts' AS mail_seller_msts,
                       EXISTS (SELECT 1 FROM email_files f
                                WHERE f.email_id = l.email_id AND f.kind = 'pdf'
                                  AND f.status IN ('matched', 'duplicate', 'unmatched')) AS mail_has_pdf
                  FROM email_links l JOIN email_messages m ON m.id = l.email_id
                 WHERE l.status = 'new' AND l.attempts < %s
                   AND (%s::text[] IS NULL OR split_part(m.mailbox, '/', 1) = ANY(%s::text[]))
                   AND (%s::text[] IS NULL OR lower(split_part(m.mailbox, '/', 1)) <> ALL(%s::text[]))
                 ORDER BY l.email_id, l.id
            """, (max_attempts, None if mailboxes is None else list(mailboxes),
                  None if mailboxes is None else list(mailboxes),
                  None if not exclude else [a.lower() for a in exclude],
                  None if not exclude else [a.lower() for a in exclude]))
            return cur.fetchall()

    def set_email_link(self, link_id: int, status: str, invoice_id: int | None = None,
                       error: str | None = None, failed: bool = False) -> None:
        with self._tx() as cur:
            cur.execute("""
                UPDATE email_links SET status=%s, invoice_id=COALESCE(%s, invoice_id),
                       last_error=%s, attempts = attempts + %s, updated_at=now()
                 WHERE id=%s
            """, (status, invoice_id, (error or "")[:1000] or None, 1 if failed else 0, link_id))

    def invoice_by_id(self, invoice_id: int) -> dict | None:
        with self._tx() as cur:
            cur.execute("""
                SELECT i.*, (x.invoice_id IS NOT NULL) AS has_xml, (p.invoice_id IS NOT NULL) AS has_pdf
                  FROM invoices i
                  LEFT JOIN invoice_xml x ON x.invoice_id = i.id
                  LEFT JOIN invoice_pdf p ON p.invoice_id = i.id
                 WHERE i.id = %s
            """, (invoice_id,))
            return cur.fetchone()

    def apply_email_pdf(self, invoice_id: int, run_id: int | None, pdf_path: str, sha256: str,
                        source_id: str = "email") -> bool:
        """PDF bản gốc lấy từ mail (đính kèm, hoặc tải bằng mã trong mail). HĐ đã có PDF → False."""
        with self._tx() as cur:
            cur.execute("""
                INSERT INTO invoice_pdf (invoice_id, pdf_path, pdf_sha256, source_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (invoice_id) DO NOTHING
                RETURNING invoice_id
            """, (invoice_id, pdf_path, sha256, source_id))
            if not cur.fetchone():
                return False
            self._finish_task(cur, invoice_id, "pdf", run_id)
            return True

    @classmethod
    def _finish_task(cls, cur, invoice_id: int, task_type: str, run_id: int | None) -> None:
        """Task (đang ở bất kỳ trạng thái nào, hoặc chưa có) → done, ghi 1 lần thử OK."""
        cur.execute("""
            INSERT INTO tasks (invoice_id, task_type, status) VALUES (%s, %s, 'done')
            ON CONFLICT (invoice_id, task_type) DO UPDATE SET
                status='done', error_kind=NULL, last_error=NULL, locked_at=NULL, updated_at=now()
            RETURNING id
        """, (invoice_id, task_type))
        cls._log_attempt(cur, cur.fetchone()["id"], run_id, True, "email", None)

    _DETAIL_EXTRA_KEYS = ("tt_khac", "hang_dac_trung", "ten_hang", "don_vi_tt", "ty_gia",
                          "tien_thue_duoc_hoan", "tinh_chat_ten")

    # HĐ gốc được nêu trong TTHDLQuan của HĐ thay thế (TCHDon=1) / điều chỉnh (TCHDon=2) — UI Spec v1.2 §3.15.
    # Khóa: cùng công ty + MST bán + ký hiệu (bỏ số mẫu ở đầu ký hiệu 7 ký tự) + số (bỏ số 0 đầu) + mẫu số nếu có.
    _RELATED_ORIGINALS_SQL = """
        SELECT o.id, CASE WHEN r.tchd = '2' THEN 5 ELSE 4 END AS new_tthai
          FROM (SELECT i.id, i.company_mst, i.nbmst, jj.j->>'tinh_chat' AS tchd,
                       upper(CASE WHEN jj.j->>'ky_hieu' ~ '^[0-9][A-Za-z0-9]{{6}}$'
                                  THEN substr(jj.j->>'ky_hieu', 2) ELSE jj.j->>'ky_hieu' END) AS sym,
                       COALESCE(CASE WHEN jj.j->>'ky_hieu_mau' ~ '^[0-9]+$' THEN (jj.j->>'ky_hieu_mau')::int END,
                                CASE WHEN jj.j->>'ky_hieu' ~ '^[0-9][A-Za-z0-9]{{6}}$'
                                     THEN left(jj.j->>'ky_hieu', 1)::int END) AS tpl,
                       NULLIF(ltrim(regexp_replace(COALESCE(jj.j->>'so_hd', ''), '[^0-9]', '', 'g'), '0'), '')::bigint
                           AS no
                  FROM invoices i
                  JOIN invoice_xml x ON x.invoice_id = i.id
                 CROSS JOIN LATERAL (SELECT x.parsed->'thong_tin_chung'->'hoa_don_lien_quan' AS j) jj
                 WHERE {scope} AND jsonb_typeof(jj.j) = 'object' AND jj.j->>'tinh_chat' IN ('1', '2')) r
          JOIN invoices o ON o.company_mst = r.company_mst AND o.nbmst = r.nbmst AND upper(o.khhdon) = r.sym
                         AND o.shdon = r.no AND (r.tpl IS NULL OR o.khmshdon = r.tpl) AND o.id <> r.id
         WHERE COALESCE(o.tthai, 1) = 1
    """

    @classmethod
    def mark_related_original(cls, cur, invoice_id: int) -> int:
        """
        HĐ vừa lưu XML thay thế / điều chỉnh 1 HĐ đã có trong DB → HĐ gốc thành "Bị thay thế" (4) / "Bị điều chỉnh" (5).
        Chỉ nâng HĐ đang "gốc" (tthai NULL/1): không hạ trạng thái Cục Thuế đã trả (vd Đã huỷ). Dòng `invoices` không được
        cập nhật lại từ danh sách GDT (upsert bỏ qua HĐ đã có), nên HĐ gốc lưu trước khi bị thay thế giữ mãi "gốc".
        """
        cur.execute("UPDATE invoices o SET tthai = u.new_tthai FROM ("
                    + cls._RELATED_ORIGINALS_SQL.format(scope="i.id = %s") + ") u WHERE o.id = u.id",
                    (invoice_id,))
        return cur.rowcount

    def related_originals(self, apply: bool = False) -> list[dict]:
        """HĐ gốc còn "gốc" dù đã có HĐ thay thế / điều chỉnh trong DB (lệnh `related-status`); `apply` = sửa luôn."""
        sql = self._RELATED_ORIGINALS_SQL.format(scope="TRUE")
        with self._tx() as cur:
            cur.execute("SELECT u.id, u.new_tthai, o.company_mst, o.khhdon, o.shdon FROM (" + sql + ") u "
                        "JOIN invoices o ON o.id = u.id ORDER BY o.company_mst, o.id")
            rows = cur.fetchall()
            if apply and rows:
                cur.execute("UPDATE invoices o SET tthai = u.new_tthai FROM (" + sql + ") u WHERE o.id = u.id")
        return rows

    @classmethod
    def replace_details(cls, cur, invoice_id: int, items: list, nguon: str) -> None:
        """Ghi lại toàn bộ dòng hàng của 1 HĐ (xóa cũ → ghi mới) trong transaction đang mở."""
        cur.execute("DELETE FROM invoice_details WHERE invoice_id=%s", (invoice_id,))
        for line_no, it in enumerate(items, 1):
            extra = {k: it[k] for k in cls._DETAIL_EXTRA_KEYS if it.get(k) not in (None, "", [], {})}
            cur.execute("""
                INSERT INTO invoice_details (invoice_id, line_no, stt, tinh_chat, ma_hhdv, ten_hhdv,
                    don_vi_tinh, so_luong, don_gia, tl_ck, st_ck, thanh_tien, thue_suat, tien_thue,
                    tong_tien, ma_nhom_nganh, extra, nguon)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (invoice_id, line_no, it.get("stt"), it.get("tinh_chat"),
                  it.get("ma_hhdv") or None, it.get("ten_hhdv") or None,
                  it.get("don_vi_tinh") or None, it.get("so_luong"), it.get("don_gia"),
                  it.get("tl_ck"), it.get("st_ck"), it.get("thanh_tien"),
                  it.get("thue_suat") or None, it.get("tien_thue"), it.get("tong_tien"),
                  it.get("ma_nhom_nganh"), Json(extra) if extra else None, nguon))

    @staticmethod
    def _mark_done(cur, task: dict, run_id: int | None) -> None:
        cur.execute("""
            UPDATE tasks SET status='done', error_kind=NULL, last_error=NULL,
                   locked_at=NULL, updated_at=now()
             WHERE id=%s
        """, (task["task_id"],))
        InvoiceStore._log_attempt(cur, task["task_id"], run_id, True, None, None)

    @staticmethod
    def _log_attempt(cur, task_id, run_id, ok, kind, error) -> None:
        cur.execute("""
            INSERT INTO task_attempts (task_id, run_id, ok, error_kind, error)
            VALUES (%s, %s, %s, %s, %s)
        """, (task_id, run_id, ok, kind, (error or "")[:2000] or None))

    # ------------------------------------------------------------------
    # Quản trị
    # ------------------------------------------------------------------
    def requeue(self, status: str, task_type: str | None = None,
                mst_tcgp: str | None = None, error_kind: str | None = None) -> int:
        """Đưa task 'dead' / 'no_source' về hàng đợi (reset số lần thử)."""
        sql = """UPDATE tasks SET status='pending', attempts=0, next_run_at=now(),
                        locked_at=NULL, updated_at=now()
                  WHERE status=%s"""
        params: list = [status]
        if task_type:
            sql += " AND task_type=%s"
            params.append(task_type)
        if error_kind:
            sql += " AND error_kind=%s"
            params.append(error_kind)
        if mst_tcgp:
            sql += " AND invoice_id IN (SELECT invoice_id FROM invoice_xml WHERE mst_tcgp=%s)"
            params.append(mst_tcgp)
        with self._tx() as cur:
            cur.execute(sql, params)
            return cur.rowcount

    def seller_mst_tcgp(self, nbmst: str) -> str | None:
        """
        NCC quen của 1 người bán: MSTTCGP hay gặp nhất trên các HĐ khác của họ (khớp MST đầy đủ,
        không có thì theo MST công ty mẹ). Dùng cho HĐ máy tính tiền, XML không ghi MSTTCGP.
        """
        nbmst = (nbmst or "").strip()
        with self._tx() as cur:
            for key, cond in ((nbmst, "i.nbmst = %s"), (nbmst.split("-")[0], "split_part(i.nbmst, '-', 1) = %s")):
                cur.execute(f"""
                    SELECT x.mst_tcgp FROM invoices i JOIN invoice_xml x ON x.invoice_id = i.id
                     WHERE {cond} AND x.mst_tcgp IS NOT NULL
                     GROUP BY x.mst_tcgp ORDER BY count(*) DESC LIMIT 1
                """, (key,))
                row = cur.fetchone()
                if row:
                    return row["mst_tcgp"]
        return None

    def seller_link_hosts(self, nbmst: str, limit: int = 5) -> list[str]:
        """
        Cổng tra cứu trong link mail của 1 người bán (nhiều link nhất trước).

        Dùng khi HĐ không có XML lẫn MSTTCGP (vd HĐ không mã, Thuế trả 500) nên không suy được NCC:
        link mail `?mst=<MST bán>&sec=…` chính là nguồn duy nhất biết người bán dùng cổng nào.
        """
        nbmst = (nbmst or "").strip()
        if not nbmst:
            return []
        with self._tx() as cur:
            cur.execute("""
                SELECT l.host, count(*) AS n
                  FROM email_links l
                 WHERE l.url ILIKE %s
                    OR l.invoice_id IN (SELECT id FROM invoices WHERE nbmst = %s)
                 GROUP BY l.host
                 ORDER BY n DESC, l.host
                 LIMIT %s
            """, (f"%mst={nbmst}%", nbmst, limit))
            return [r["host"] for r in cur.fetchall()]

    def no_source_without_tcgp(self) -> list:
        """Task PDF đang 'no_source' vì XML không có MSTTCGP (HĐ máy tính tiền) — để định tuyến lại."""
        with self._tx() as cur:
            cur.execute("""
                SELECT t.id AS task_id, i.nbmst, x.lookup_url, x.parsed -> 'tt_khac' AS tt_khac
                  FROM tasks t JOIN invoices i ON i.id = t.invoice_id
                  JOIN invoice_xml x ON x.invoice_id = i.id
                 WHERE t.task_type = 'pdf' AND t.status = 'no_source' AND t.error_kind = 'no_source'
                   AND x.mst_tcgp IS NULL
            """)
            return cur.fetchall()

    def requeue_tasks(self, task_ids: list) -> int:
        """Đưa đúng các task này về hàng đợi (reset số lần thử)."""
        if not task_ids:
            return 0
        with self._tx() as cur:
            cur.execute("""
                UPDATE tasks SET status='pending', attempts=0, next_run_at=now(),
                       locked_at=NULL, updated_at=now()
                 WHERE id = ANY(%s)
            """, (list(task_ids),))
            return cur.rowcount

    def set_provider_source(self, mst_tcgp: str, source_id: str | None,
                            name: str | None = None) -> int:
        """Gắn adapter cho 1 đơn vị cung cấp HĐĐT, rồi đưa các task PDF đang chờ về hàng đợi."""
        with self._tx() as cur:
            cur.execute("""
                INSERT INTO einvoice_providers (mst_tcgp, name, source_id)
                VALUES (%s, %s, %s)
                ON CONFLICT (mst_tcgp) DO UPDATE SET
                    source_id = EXCLUDED.source_id,
                    name = COALESCE(EXCLUDED.name, einvoice_providers.name)
            """, (mst_tcgp, name, source_id))
        if not source_id:
            return 0
        return self.requeue("no_source", task_type="pdf", mst_tcgp=mst_tcgp)

    def last_ok_run(self, command: str, on_day: date) -> bool:
        """Đã có lượt `command` chạy thành công trong ngày `on_day` chưa."""
        with self._tx() as cur:
            cur.execute("""
                SELECT 1 FROM job_runs
                 WHERE command=%s AND status='ok'
                   AND (started_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date = %s
                 LIMIT 1
            """, (command, on_day))
            return cur.fetchone() is not None

    def start_run(self, command: str) -> int:
        with self._tx() as cur:
            cur.execute("INSERT INTO job_runs (command) VALUES (%s) RETURNING id", (command,))
            return cur.fetchone()["id"]

    def finish_run(self, run_id: int, status: str, stats: dict) -> None:
        with self._tx() as cur:
            cur.execute("""
                UPDATE job_runs SET finished_at=now(), status=%s, stats=%s WHERE id=%s
            """, (status, Json(stats, dumps=_json_dumps), run_id))

    def begin_run_company(self, run_id: int, company_mst: str) -> None:
        """Mốc bắt đầu của 1 công ty trong lượt chạy. Gọi lại không sao (giữ mốc đầu)."""
        with self._tx() as cur:
            cur.execute("""
                INSERT INTO job_run_companies (run_id, company_mst) VALUES (%s, %s)
                ON CONFLICT (run_id, company_mst) DO NOTHING
            """, (run_id, company_mst))

    def finish_run_company(self, run_id: int, company_mst: str, status: str,
                           stats: dict) -> None:
        """Kết quả của 1 công ty trong lượt chạy.

        `tick` gọi hai lần cho cùng một công ty — một lần sau phần GDT, một lần sau
        phần PDF — nên stats được **trộn** chứ không ghi đè: khóa của lượt sau thắng,
        khóa chỉ có ở lượt trước vẫn còn.
        """
        with self._tx() as cur:
            cur.execute("""
                INSERT INTO job_run_companies (run_id, company_mst, finished_at, status, stats)
                     VALUES (%s, %s, now(), %s, %s)
                ON CONFLICT (run_id, company_mst) DO UPDATE
                    SET finished_at = now(),
                        status      = EXCLUDED.status,
                        stats       = job_run_companies.stats || EXCLUDED.stats
            """, (run_id, company_mst, status, Json(stats, dumps=_json_dumps)))

    def status_report(self) -> dict:
        with self._tx() as cur:
            cur.execute("""
                SELECT task_type, status, count(*) AS n FROM tasks
                 GROUP BY task_type, status ORDER BY task_type, status
            """)
            counts = cur.fetchall()
            cur.execute("""
                SELECT task_type, status, error_kind, count(*) AS n FROM tasks
                 WHERE status IN ('pending','dead') AND error_kind IS NOT NULL
                 GROUP BY task_type, status, error_kind ORDER BY n DESC
            """)
            errors = cur.fetchall()
            cur.execute("""
                SELECT x.mst_tcgp, p.name, count(*) AS n, min(x.lookup_url) AS lookup_url
                  FROM tasks t
                  JOIN invoice_xml x ON x.invoice_id = t.invoice_id
                  LEFT JOIN einvoice_providers p ON p.mst_tcgp = x.mst_tcgp
                 WHERE t.task_type='pdf' AND t.status='no_source' AND t.error_kind='no_source'
                 GROUP BY x.mst_tcgp, p.name ORDER BY n DESC
            """)
            providers = cur.fetchall()
            cur.execute("""
                SELECT x.mst_tcgp, i.nbmst, min(i.nbten) AS nbten, count(*) AS n
                  FROM tasks t
                  JOIN invoices i ON i.id = t.invoice_id
                  JOIN invoice_xml x ON x.invoice_id = t.invoice_id
                 WHERE t.task_type='pdf' AND t.status='no_source' AND t.error_kind='no_portal'
                 GROUP BY x.mst_tcgp, i.nbmst ORDER BY n DESC
            """)
            no_portal = cur.fetchall()
            cur.execute("""
                SELECT i.nbmst, min(i.nbten) AS nbten, count(*) AS n
                  FROM tasks t JOIN invoices i ON i.id = t.invoice_id
                 WHERE t.task_type='xml' AND t.error_kind='summary_only' AND t.status='no_source'
                 GROUP BY i.nbmst ORDER BY n DESC
            """)
            summary_only = cur.fetchall()
            cur.execute("""
                SELECT id, command, started_at, finished_at, status, stats
                  FROM job_runs ORDER BY id DESC LIMIT 5
            """)
            runs = cur.fetchall()
            cur.execute("""
                SELECT status, count(*) AS n FROM email_messages WHERE is_invoice
                 GROUP BY status ORDER BY n DESC
            """)
            mails = cur.fetchall()
            cur.execute("""
                SELECT kind, status, count(*) AS n FROM email_files GROUP BY kind, status ORDER BY kind, n DESC
            """)
            mail_files = cur.fetchall()
            cur.execute("""
                SELECT host, count(*) AS n, count(code) AS with_code FROM email_links
                 WHERE status='new' GROUP BY host ORDER BY n DESC LIMIT 20
            """)
            mail_links = cur.fetchall()
        return {"counts": counts, "errors": errors, "providers": providers,
                "no_portal": no_portal, "summary_only": summary_only, "runs": runs,
                "mails": mails, "mail_files": mail_files, "mail_links": mail_links}


def _json_dumps(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, default=str)
