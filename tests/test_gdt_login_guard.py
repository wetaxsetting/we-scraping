"""Không đăng nhập lại GDT bằng mật khẩu Thuế đã từ chối (Thuế khóa tài khoản sau 5 lần sai).

Không gọi GDT, không chạm DB thật: api_client / gdt_login_guard / weinvoice_bridge đều được thay.
"""
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "web"))

import api_client  # noqa: E402
import gdt_login_guard  # noqa: E402
import invoice_job  # noqa: E402

WRONG_PW = "Tên đăng nhập hoặc mật khẩu không đúng"
LOCKED = "Tài khoản đã bị khoá vì đã nhập sai thông tin quá số lần quy định"


# --- phân loại câu lỗi ------------------------------------------------------

@pytest.mark.parametrize("msg,expected", [
    (WRONG_PW, "bad_credentials"),
    (LOCKED, "locked"),
    ("Tài khoản đã bị khóa", "locked"),
    ("Mã captcha không đúng.", "captcha"),
    ("Mã xác nhận không chính xác", "captcha"),
    ("Xác thực thất bại: sai mật khẩu", "bad_credentials"),   # có chữ "xác thực" vẫn là sai mật khẩu
    ("Internal Server Error", "other"),
    ("", "other"),
])
def test_classify_login_failure(msg, expected):
    assert api_client.classify_login_failure(msg) == expected


# --- authenticate_auto: chỉ thử lại khi sai captcha -------------------------

class _Solver:
    def solve(self, svg):
        return "ABCDEF", 0.99


@pytest.fixture()
def gdt(monkeypatch):
    answers = []
    calls = []
    monkeypatch.setattr(api_client, "_get_solver", lambda: _Solver())
    monkeypatch.setattr(api_client, "fetch_captcha", lambda: {"ckey": "k", "image_svg": "<svg/>"})

    def fake_auth(username, password, ckey, cvalue):
        calls.append(password)
        return answers.pop(0)
    monkeypatch.setattr(api_client, "authenticate", fake_auth)
    return answers, calls


def test_wrong_captcha_is_retried_then_ok(gdt):
    answers, calls = gdt
    answers += [{"ok": False, "message": "Mã captcha không đúng."}, {"ok": True, "token": "t"}]
    r = api_client.authenticate_auto("u", "p", delay=0)
    assert r["ok"] and r["attempts"] == 2 and r["reason"] == "ok" and len(calls) == 2


@pytest.mark.parametrize("msg,reason", [(WRONG_PW, "bad_credentials"), (LOCKED, "locked")])
def test_wrong_password_or_locked_is_never_retried(gdt, msg, reason):
    answers, calls = gdt
    answers += [{"ok": False, "message": msg}] * 6
    r = api_client.authenticate_auto("u", "p", delay=0)
    assert not r["ok"] and r["reason"] == reason and len(calls) == 1


def test_captcha_exhausted_reason(gdt):
    answers, calls = gdt
    answers += [{"ok": False, "message": "Mã captcha không đúng."}] * 3
    r = api_client.authenticate_auto("u", "p", max_retries=3, delay=0)
    assert not r["ok"] and r["reason"] == "captcha" and len(calls) == 3


# --- TokenProvider: chặn trước khi gọi Thuế ---------------------------------

class _Store:
    def __init__(self):
        self.tokens = {}

    def get_token(self, mst):
        return None

    def save_token(self, mst, token, expires):
        self.tokens[mst] = token

    def invalidate_token(self, mst):
        pass

    def login_lock(self, mst):
        import contextlib
        return contextlib.nullcontext()


@pytest.fixture()
def guard(monkeypatch):
    state = {"blocks": {}, "recorded": [], "cleared": [], "marked": [], "auth": [],
             "rejected_row": None, "connected_since": None, "winv_now": None}

    def check(store, username, password):
        return next((b for b in state["blocks"].get(username, []) if b["pw"] == password), None)

    def account_block(store, username):
        rows = state["blocks"].get(username, [])
        return max(rows, key=lambda b: b["blocked_at"]) if rows else None

    def record(store, username, mst, reason, message, password):
        state["recorded"].append((username, mst, reason))
        state["blocks"].setdefault(username, []).append(
            {"pw": password, "reason": reason, "message": message, "blocked_at": datetime(2026, 11, 10, 9, 0)})

    def clear(store, u):
        state["cleared"].append(u)
        state["blocks"].pop(u, None)

    monkeypatch.setattr(gdt_login_guard, "check", check)
    monkeypatch.setattr(gdt_login_guard, "account_block", account_block)
    monkeypatch.setattr(gdt_login_guard, "record", record)
    monkeypatch.setattr(gdt_login_guard, "clear", clear)
    monkeypatch.setattr(invoice_job.weinvoice_bridge, "mark_login_failed",
                        lambda store, mst, u, msg: state["marked"].append(mst))
    monkeypatch.setattr(invoice_job.weinvoice_bridge, "rejected_connection",
                        lambda store, mst, u: state["rejected_row"])
    monkeypatch.setattr(invoice_job.weinvoice_bridge, "connected_since",
                        lambda store, mst, u, since: state["connected_since"])
    return state


def _provider(monkeypatch, state, answer, env_pw="pw1", winv_pw=None):
    monkeypatch.setattr(invoice_job, "gdt_password", lambda company: env_pw or "")
    calls = {"n": 0}

    def password_for(store, mst, u):
        # lần đọc thứ 2 trong cùng lượt = đọc lại sau khi Thuế từ chối (_reconnected_meanwhile)
        calls["n"] += 1
        return state["winv_now"] if calls["n"] > 1 and state["winv_now"] else winv_pw
    monkeypatch.setattr(invoice_job.weinvoice_bridge, "password_for", password_for)

    def fake_auto(username, password, max_retries=6):
        state["auth"].append(password)
        return answer
    monkeypatch.setattr(invoice_job.api_client, "authenticate_auto", fake_auto)
    monkeypatch.setattr(invoice_job.api_client, "jwt_expiry", lambda t: None)
    company = {"company_mst": "3600823561", "gdt_username": "3600823561-U002"}
    return invoice_job.TokenProvider(_Store(), company, Counter())


def test_wrong_password_blocks_next_runs_without_calling_gdt(monkeypatch, guard):
    bad = {"ok": False, "message": WRONG_PW, "attempts": 1, "reason": "bad_credentials"}
    with pytest.raises(invoice_job.LoginError):
        _provider(monkeypatch, guard, bad).get()
    assert guard["recorded"] == [("3600823561-U002", "3600823561", "bad_credentials")]
    # lượt sau (tick / sync-lists / worker), cùng mật khẩu → không gọi Thuế
    for _ in range(5):
        with pytest.raises(invoice_job.LoginError, match="Không đăng nhập"):
            _provider(monkeypatch, guard, bad).get()
    assert guard["auth"] == ["pw1"]
    # màn Kết nối Cục Thuế được báo lỗi (bridge chỉ đổi dòng CONNECTED của đúng tài khoản; .env-only: 0 dòng)
    assert guard["marked"] == ["3600823561"]


BAD = {"ok": False, "message": WRONG_PW, "attempts": 1, "reason": "bad_credentials"}
GOOD = {"ok": True, "token": "jwt", "message": "", "attempts": 1, "reason": "ok"}


def test_locked_account_never_tries_another_password_on_its_own(monkeypatch, guard):
    """09/12: khoá theo tài khoản — mật khẩu .env mới / mật khẩu khác cũng không được job tự thử."""
    with pytest.raises(invoice_job.LoginError):
        _provider(monkeypatch, guard, BAD).get()
    for pw in ("pw2", "pw3"):
        with pytest.raises(invoice_job.LoginError, match="Kết nối Cục Thuế"):
            _provider(monkeypatch, guard, GOOD, env_pw=pw).get()
    assert guard["auth"] == ["pw1"]


def test_customer_reconnect_unlocks(monkeypatch, guard):
    """Khách cập nhật mật khẩu trên WeInvoice, login-test thành công (`clear`) → job chạy tiếp."""
    with pytest.raises(invoice_job.LoginError):
        _provider(monkeypatch, guard, BAD, env_pw=None, winv_pw="cu").get()
    gdt_login_guard.clear(None, "3600823561-U002")        # internal_api login-test OK
    assert _provider(monkeypatch, guard, GOOD, env_pw=None, winv_pw="moi").get() == "jwt"
    assert guard["auth"] == ["cu", "moi"]


def test_reconnect_seen_on_weinvoice_unlocks_without_login_test_clear(monkeypatch, guard):
    """Login-test không xoá được chặn (API nội bộ không có DB): dòng CONNECTED kiểm sau lúc chặn, bằng mật khẩu
    chưa từng bị từ chối → job tự bỏ chặn."""
    with pytest.raises(invoice_job.LoginError):
        _provider(monkeypatch, guard, BAD, env_pw=None, winv_pw="cu").get()
    guard["connected_since"] = "moi"
    assert _provider(monkeypatch, guard, GOOD, env_pw=None, winv_pw="moi").get() == "jwt"
    # bỏ chặn trước khi gọi Thuế (rồi xoá chặn lần nữa sau khi đăng nhập OK, như mọi lần đăng nhập thành công)
    assert guard["cleared"][0] == "3600823561-U002" and guard["auth"] == ["cu", "moi"]


def test_no_reconnect_on_weinvoice_stays_locked(monkeypatch, guard):
    """Không có dòng CONNECTED kiểm sau lúc chặn (khách chưa kết nối lại ở form) → vẫn khoá, không gọi Thuế."""
    with pytest.raises(invoice_job.LoginError):
        _provider(monkeypatch, guard, BAD, env_pw=None, winv_pw="cu").get()
    guard["connected_since"] = None
    with pytest.raises(invoice_job.LoginError, match="Không đăng nhập"):
        _provider(monkeypatch, guard, GOOD, env_pw=None, winv_pw="cu").get()
    assert guard["cleared"] == [] and guard["auth"] == ["cu"]


def test_rejected_weinvoice_connection_does_not_fall_back_to_env(monkeypatch, guard):
    """Dòng WeInvoice đang ERROR (chặn đã bị xoá tay / ở máy khác) → vẫn chờ khách, không thử HDT_PASSWORD_<MST>."""
    guard["rejected_row"] = {"conn_stts": "ERROR", "conn_msg": WRONG_PW}
    with pytest.raises(invoice_job.LoginError, match="chờ cập nhật mật khẩu"):
        _provider(monkeypatch, guard, GOOD, env_pw="env", winv_pw=None).get()
    assert guard["auth"] == []


def test_password_changed_during_login_does_not_lock_new_connection(monkeypatch, guard):
    """Thuế từ chối mật khẩu cũ đúng lúc khách vừa kết nối lại bằng mật khẩu mới → không khoá, không đánh ERROR."""
    guard["winv_now"] = "moi"
    with pytest.raises(invoice_job.LoginError):
        _provider(monkeypatch, guard, BAD, env_pw=None, winv_pw="cu").get()
    assert guard["recorded"] == [] and guard["marked"] == []


def test_captcha_failure_does_not_block(monkeypatch, guard):
    cap = {"ok": False, "message": "Thử 6 lần không được", "attempts": 6, "reason": "captcha"}
    for _ in range(2):
        with pytest.raises(invoice_job.LoginError):
            _provider(monkeypatch, guard, cap).get()
    assert guard["recorded"] == [] and guard["auth"] == ["pw1", "pw1"]


def test_weinvoice_password_rejected_marks_connection_error(monkeypatch, guard):
    locked = {"ok": False, "message": LOCKED, "attempts": 1, "reason": "locked"}
    with pytest.raises(invoice_job.LoginError):
        _provider(monkeypatch, guard, locked, env_pw=None, winv_pw="winv").get()
    assert guard["recorded"][0][2] == "locked" and guard["marked"] == ["3600823561"]


def test_weinvoice_password_wins_over_env(monkeypatch, guard):
    good = {"ok": True, "token": "jwt", "message": "", "attempts": 1, "reason": "ok"}
    assert _provider(monkeypatch, guard, good, env_pw="cu", winv_pw="moi").get() == "jwt"
    assert guard["auth"] == ["moi"]


def test_env_password_used_when_not_on_weinvoice(monkeypatch, guard):
    good = {"ok": True, "token": "jwt", "message": "", "attempts": 1, "reason": "ok"}
    assert _provider(monkeypatch, guard, good, env_pw="env", winv_pw=None).get() == "jwt"
    assert guard["auth"] == ["env"]


def test_no_password_anywhere_never_calls_gdt(monkeypatch, guard):
    good = {"ok": True, "token": "jwt", "message": "", "attempts": 1, "reason": "ok"}
    with pytest.raises(invoice_job.LoginError, match="Thiếu mật khẩu"):
        _provider(monkeypatch, guard, good, env_pw=None, winv_pw=None).get()
    assert guard["auth"] == []


def test_undecryptable_weinvoice_password_does_not_fall_back(monkeypatch, guard):
    good = {"ok": True, "token": "jwt", "message": "", "attempts": 1, "reason": "ok"}
    tp = _provider(monkeypatch, guard, good, env_pw="env")

    def bad_key(store, mst, u):
        raise ValueError("không giải mã được mật khẩu WeInvoice (sai WEINVOICE_SECRET_KEY?)")
    monkeypatch.setattr(invoice_job.weinvoice_bridge, "password_for", bad_key)
    with pytest.raises(invoice_job.LoginError, match="WEINVOICE_SECRET_KEY"):
        tp.get()
    assert guard["auth"] == []


def test_generic_hdt_password_is_never_used(monkeypatch):
    """HDT_PASSWORD chung từng bị gửi cho MST thiếu khóa riêng → Thuế khóa tài khoản."""
    monkeypatch.setenv("HDT_PASSWORD", "mat-khau-cong-ty-khac")
    monkeypatch.delenv("HDT_PASSWORD_3603512483_001", raising=False)
    assert invoice_job.gdt_password({"company_mst": "3603512483-001"}) == ""
    monkeypatch.setenv("HDT_PASSWORD_3603512483_001", "rieng")
    assert invoice_job.gdt_password({"company_mst": "3603512483-001"}) == "rieng"


# --- vân tay mật khẩu -------------------------------------------------------

def test_fingerprint_depends_on_user_and_password(monkeypatch):
    monkeypatch.setenv("WEINVOICE_SECRET_KEY", "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=")
    a = gdt_login_guard.fingerprint("u", "p")
    assert a == gdt_login_guard.fingerprint("u", "p")
    assert a != gdt_login_guard.fingerprint("u", "p2") != gdt_login_guard.fingerprint("u2", "p")
    assert "p" not in a and len(a) == 64


# --- internal API: form WeInvoice là nơi duy nhất được gửi mật khẩu lên Thuế ----------

@pytest.fixture()
def api(monkeypatch):
    import internal_api
    monkeypatch.setenv("SCRAPING_INTERNAL_API_KEY", "k-123")
    st = {"calls": [], "recorded": [], "cleared": [], "marked": [], "msg": [], "answer": None}
    monkeypatch.setattr(internal_api, "_guard_store", lambda: object())
    monkeypatch.setattr(gdt_login_guard, "check", lambda s, u, p: pytest.fail("form không được chặn trước"))
    monkeypatch.setattr(gdt_login_guard, "record", lambda s, u, m, r, msg, p: st["recorded"].append((u, r)))
    monkeypatch.setattr(gdt_login_guard, "clear", lambda s, u: st["cleared"].append(u))
    monkeypatch.setattr(internal_api.weinvoice_bridge, "mark_login_failed",
                        lambda s, m, u, msg: st["marked"].append(m))
    monkeypatch.setattr(internal_api.weinvoice_bridge, "update_rejected_message",
                        lambda s, m, u, msg: st["msg"].append((m, msg)))

    def fake_auth(username, password, max_retries=6):
        st["calls"].append(password)
        return st["answer"]
    monkeypatch.setattr(internal_api.api_client, "authenticate_auto", fake_auth)
    client = internal_api.app.test_client()

    def post(password, mst="3603379922"):
        return client.post("/internal/gdt/login-test", json={"mst": mst, "password": password},
                           headers={"X-Api-Key": "k-123"}).get_json()
    st["post"] = post
    return st


def test_form_always_sends_password_even_if_gdt_rejected_it_before(api):
    """09/12: khách nhập lại đúng mật khẩu đã bị Thuế trả "bị khoá" (Thuế đã mở khoá) → vẫn gửi, Thuế nhận → mở."""
    api["answer"] = {"ok": False, "token": "", "message": LOCKED, "attempts": 1, "reason": "locked"}
    j = api["post"]("B")
    assert j["reason"] == "rejected" and api["calls"] == ["B"]
    api["answer"] = {"ok": True, "token": "jwt", "message": "", "attempts": 1, "reason": "ok"}
    j = api["post"]("B")
    assert j["ok"] and api["calls"] == ["B", "B"] and api["cleared"] == ["3603379922"]


def test_form_wrong_password_message_is_clear_and_does_not_lock_jobs(api):
    api["answer"] = {"ok": False, "token": "", "message": WRONG_PW, "attempts": 1, "reason": "bad_credentials"}
    j = api["post"]("sai")
    assert j["reason"] == "rejected"
    assert "kiểm tra cẩn thận lại mật khẩu" in j["message"] and "hoadondientu.gdt.gov.vn" in j["message"]
    assert "5 lần" in j["message"] and WRONG_PW in j["message"]
    # mật khẩu khách vừa gõ chưa được lưu → không chặn job, không đánh ERROR dòng CONNECTED
    assert api["recorded"] == [] and api["marked"] == []
    assert api["msg"] == [("3603379922", WRONG_PW)]          # dòng đang ERROR hiện câu mới nhất


def test_form_locked_account_message_and_locks_jobs(api):
    api["answer"] = {"ok": False, "token": "", "message": LOCKED, "attempts": 1, "reason": "locked"}
    j = api["post"]("B")
    assert "đang bị Cục Thuế khoá" in j["message"] and "mở khoá" in j["message"]
    assert api["recorded"] == [("3603379922", "locked")] and api["marked"] == ["3603379922"]


def test_form_captcha_trouble_is_unavailable_and_records_nothing(api):
    api["answer"] = {"ok": False, "token": "", "message": "Thử 6 lần không được", "attempts": 6, "reason": "captcha"}
    j = api["post"]("B")
    assert j["reason"] == "unavailable" and api["recorded"] == [] and api["msg"] == []


def test_removed_mst_says_so_instead_of_env_hint(monkeypatch, guard):
    """26/11: MST gỡ khỏi WeInvoice → câu báo nói rõ, không gợi ý .env; vẫn không gọi Thuế."""
    good = {"ok": True, "token": "jwt", "message": "", "attempts": 1, "reason": "ok"}
    tp = _provider(monkeypatch, guard, good, env_pw=None, winv_pw=None)
    monkeypatch.setattr(invoice_job.weinvoice_bridge, "removed_from_weinvoice", lambda store, mst: True)
    with pytest.raises(invoice_job.LoginError, match="đã bị xoá khỏi WeInvoice") as exc:
        tp.get()
    assert "HDT_PASSWORD" not in str(exc.value)
    assert guard["auth"] == []


# --- hàm DB (con trỏ giả, không chạm DB thật) --------------------------------

class _Cur:
    def __init__(self, results):
        self.results = list(results)      # mỗi execute lấy 1 phần tử: list dòng
        self.sql = []
        self._rows = []
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        self._rows = self.results.pop(0) if self.results else []
        self.rowcount = len(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _DbStore:
    def __init__(self, *results):
        self.cur = _Cur(results)

    def _tx(self):
        import contextlib
        return contextlib.nullcontext(self.cur)


def test_account_block_ignores_password_and_returns_latest(monkeypatch):
    monkeypatch.setattr(gdt_login_guard, "_ensure", lambda store: None)
    old = {"blocked_at": datetime(2026, 11, 10, 9, 0), "reason": "bad_credentials"}
    new = {"blocked_at": datetime(2026, 12, 1, 9, 0), "reason": "locked"}
    store = _DbStore([old, new])
    assert gdt_login_guard.account_block(store, "u") is new
    sql, params = store.cur.sql[0]
    assert params == ("u",) and "pw_fingerprint" not in sql
    assert gdt_login_guard.account_block(_DbStore([]), "u") is None


def test_describe_points_customer_to_weinvoice():
    text = gdt_login_guard.describe({"reason": "locked", "message": LOCKED,
                                     "blocked_at": datetime(2026, 12, 1, 2, 0)})
    assert "Kết nối Cục Thuế" in text and "HDT_PASSWORD" not in text


def test_connected_since_compares_utc_check_time(monkeypatch):
    import weinvoice_bridge
    from datetime import timedelta, timezone
    monkeypatch.setattr(weinvoice_bridge, "decrypt", lambda v: "plain-" + v)
    store = _DbStore([{"ok": True}], [{"gdt_pw_enc": "enc"}])
    since = datetime(2026, 12, 1, 9, 0, 5, tzinfo=timezone(timedelta(hours=7)))
    assert weinvoice_bridge.connected_since(store, "3600823561", "3600823561-U002", since) == "plain-enc"
    sql, params = store.cur.sql[1]
    assert "conn_chk_dtm >=" in sql and "CONNECTED" in sql
    assert params == ("3600823561", "3600823561-U002", "20261201020005")
    assert weinvoice_bridge.connected_since(store, "x", None, None) is None


def test_clear_reconnected_blocks_uses_latest_rejection_time():
    import weinvoice_bridge
    store = _DbStore([{"ok": True}], [{"ok": True}], [{"gdt_username": "a"}, {"gdt_username": "a"}])
    assert weinvoice_bridge.clear_reconnected_blocks(store) == ["a"]
    sql = store.cur.sql[2][0]
    assert "DELETE FROM gdt_login_blocks" in sql and "max(blocked_at)" in sql
    assert "x.conn_chk_dtm >= b.dtm" in sql and "x.conn_stts = 'CONNECTED'" in sql


def test_record_refreshes_blocked_at_on_every_rejection(monkeypatch):
    """Mốc mở khoá so với lần Thuế từ chối GẦN NHẤT: bị từ chối lại sau khi kết nối → không tự mở lại (không vòng lặp)."""
    monkeypatch.setattr(gdt_login_guard, "_ensure", lambda store: None)
    monkeypatch.setenv("WEINVOICE_SECRET_KEY", "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=")
    store = _DbStore([])
    gdt_login_guard.record(store, "u", "m", "bad_credentials", WRONG_PW, "p")
    assert "blocked_at = now()" in store.cur.sql[0][0].split("DO UPDATE")[1]


def test_update_rejected_message_never_touches_connected_rows():
    import weinvoice_bridge
    store = _DbStore([{"ok": True}], [])
    weinvoice_bridge.update_rejected_message(store, "3603379922", None, LOCKED)
    sql, params = store.cur.sql[1]
    assert "conn_stts IN ('ERROR', 'EXPIRED')" in sql and "SET conn_msg" in sql and "conn_stts =" not in sql.split("WHERE")[0]
    assert params[0] == LOCKED and params[2:] == ("3603379922", "3603379922")


def test_mark_blocked_connections_only_rows_checked_before_the_block():
    import weinvoice_bridge
    store = _DbStore([{"ok": True}], [{"ok": True}], [{"cmpn_mst": "3600823561"}])
    assert weinvoice_bridge.mark_blocked_connections(store) == ["3600823561"]
    sql = store.cur.sql[2][0]
    assert "conn_stts = 'ERROR'" in sql and "COALESCE(c.conn_chk_dtm, c.reg_dtm, '') < b.dtm" in sql


def test_rejected_connection_ignores_never_connected_rows():
    import weinvoice_bridge
    store = _DbStore([{"ok": True}], [{"conn_stts": "ERROR", "conn_msg": WRONG_PW}])
    assert weinvoice_bridge.rejected_connection(store, "3600823561", "3600823561-U002")["conn_stts"] == "ERROR"
    sql, params = store.cur.sql[1]
    assert "('ERROR', 'EXPIRED')" in sql and "PENDING" not in sql and "NEED_PASSWORD" not in sql
    assert params == {"mst": "3600823561", "u": "3600823561-U002"}
