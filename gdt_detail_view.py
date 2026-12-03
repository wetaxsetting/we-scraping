"""
Trang "Xem hóa đơn" kiểu cổng Thuế dựng từ JSON chi tiết GDT (`/query/invoices/detail`) — cho HĐ Thuế
không có XML (export-xml trả 500, vd "Không tồn tại hồ sơ gốc của hóa đơn.", hoặc HĐ gửi theo bảng tổng hợp).

ZIP export-xml có sẵn `invoice.html` (GDT dựng từ XML) → `gdt_pdf.render`. HĐ không có XML thì không có
trang đó, nên ở đây tự dựng cùng bố cục + CSS của GDT (`assets/gdt_view/invoice.css`, lấy nguyên từ ZIP:
289/300 ZIP cùng 1 bản CSS, 300/300 cùng ảnh nền) rồi in bằng `gdt_pdf.render_html`.

Khác bản từ ZIP: không có QR, không có khung chữ ký (không có XML ký số), cuối trang ghi rõ đây là bản
dựng từ dữ liệu tra cứu. Đầu vào lấy từ DB (phần đầu `invoices` + `list_raw`, dòng hàng `invoice_details`)
nên dựng lại được không cần gọi GDT.
"""
from __future__ import annotations

from datetime import date, datetime
from html import escape
from pathlib import Path

ASSET_DIR = Path(__file__).resolve().parent / "assets" / "gdt_view"
CSS_FILE = ASSET_DIR / "invoice.css"
BG_FILE = ASSET_DIR / "viewinvoice-bg.jpg"

TINH_CHAT = {1: "Hàng hóa, dịch vụ", 2: "Khuyến mại", 3: "Chiết khấu thương mại", 4: "Ghi chú, diễn giải"}

NOTE = ("Bản thể hiện dựng từ dữ liệu tra cứu trên cổng Cục Thuế (hoadondientu.gdt.gov.vn) — "
        "Cục Thuế không có tệp XML của hóa đơn này nên không có chữ ký số và mã QR.")
NOTE_SUMMARY = "Người bán gửi Cục Thuế theo bảng tổng hợp: các dòng là tổng tiền theo thuế suất."


def _num(v):
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def money(v) -> str:
    """Số kiểu Việt Nam: 1.234.567 / 12,5 (bỏ số 0 thừa sau dấu phẩy)."""
    n = _num(v)
    if n is None:
        return ""
    neg = n < 0
    s = f"{abs(n):,.6f}".rstrip("0").rstrip(".")
    whole, _, frac = s.partition(".")
    out = whole.replace(",", ".") + ("," + frac if frac else "")
    return ("-" if neg else "") + out


def _day(inv: dict) -> str:
    d = inv.get("ngay_lap")
    if isinstance(d, str):
        try:
            d = date.fromisoformat(d[:10])
        except ValueError:
            d = None
    if not isinstance(d, (date, datetime)) and isinstance(inv.get("tdlap"), str):
        import api_client       # tdlap là giờ UTC → đổi sang ngày VN
        d = api_client.tdlap_vn(inv)
    if not isinstance(d, (date, datetime)):
        return ""
    return f"Ngày {d.day:02d} tháng {d.month:02d} năm {d.year}"


def _txt(v) -> str:
    return escape(str(v)) if v not in (None, "") else ""


def _item(label: str, value) -> str:
    return (f'<li><div class="data-item"><div class="di-label"><span>{escape(label)}:</span></div>'
            f'<div class="di-value"><div>{_txt(value)}</div></div></div></li>')


def _rate_summary(inv: dict, lines: list[dict]) -> list[tuple[str, float | None, float | None]]:
    """Bảng tổng theo thuế suất: `thttltsuat` của GDT, thiếu thì cộng từ dòng hàng."""
    out = []
    for r in inv.get("thttltsuat") or []:
        if isinstance(r, dict):
            out.append((str(r.get("tsuat") or r.get("ltsuat") or ""), _num(r.get("thtien")), _num(r.get("tthue"))))
    if out:
        return out
    agg: dict[str, list] = {}
    for ln in lines:
        rate = ln.get("thue_suat")
        if not rate:
            continue
        a = agg.setdefault(rate, [0.0, None])
        a[0] += _num(ln.get("thanh_tien")) or 0
        if _num(ln.get("tien_thue")) is not None:
            a[1] = (a[1] or 0) + _num(ln.get("tien_thue"))
    return [(k, v[0], v[1]) for k, v in agg.items()]


def build_html(inv: dict, lines: list[dict]) -> str:
    """
    `inv`: phần đầu HĐ — khóa như JSON GDT (nbten, nbmst, nbdchi, nmten, nmmst, tgtttbso, thttltsuat…) cộng
    `ngay_lap` (ngày VN) nếu có. `lines`: dòng hàng dạng `gdt_detail.items` / bảng `invoice_details`.
    """
    css = CSS_FILE.read_text(encoding="utf-8")
    title = (inv.get("tlhdon") or inv.get("thdon") or "Hóa đơn giá trị gia tăng").upper()
    summary = str(inv.get("hthdon")) == "2"

    seller = [
        _item("Tên người bán", inv.get("nbten")),
        _item("Mã số thuế", inv.get("nbmst")),
        _item("Địa chỉ", inv.get("nbdchi")),
        _item("Điện thoại", inv.get("nbsdthoai")),
        _item("Số tài khoản", " ".join(x for x in (inv.get("nbstkhoan"), inv.get("nbtnhang")) if x)),
    ]
    buyer = [
        _item("Tên người mua", inv.get("nmten")),
        _item("Họ tên người mua", inv.get("nmtnmua")),
        _item("Mã số thuế", inv.get("nmmst")),
        _item("Địa chỉ", inv.get("nmdchi")),
        _item("Số tài khoản", " ".join(x for x in (inv.get("nmstkhoan"), inv.get("nmtnhang")) if x)),
        _item("Hình thức thanh toán", inv.get("thtttoan")),
    ]
    if inv.get("mkhang"):
        buyer.append(_item("Mã khách hàng", inv.get("mkhang")))
    if inv.get("dvtte") and str(inv.get("dvtte")).upper() not in ("VND", "VNĐ"):
        buyer.append(_item("Đơn vị tiền tệ", f"{inv.get('dvtte')} (tỷ giá {money(inv.get('tgia'))})"))

    rows = []
    for i, ln in enumerate(lines, 1):
        tc = ln.get("tinh_chat")
        rows.append(
            "<tr>"
            f'<td class="tx-center">{_txt(ln.get("stt") or i)}</td>'
            f'<td class="tx-left"><span>{escape(TINH_CHAT.get(int(tc), "")) if tc else ""}</span></td>'
            f'<td class="tx-left">{_txt(ln.get("ten_hhdv"))}</td>'
            f'<td class="tx-left">{_txt(ln.get("don_vi_tinh"))}</td>'
            f'<td class="tx-center">{money(ln.get("so_luong"))}</td>'
            f'<td class="tx-center">{money(ln.get("don_gia"))}</td>'
            f'<td class="tx-center">{money(ln.get("st_ck"))}</td>'
            f'<td class="tx-center">{_txt(ln.get("thue_suat"))}</td>'
            f'<td class="tx-center">{money(ln.get("thanh_tien"))}</td>'
            "</tr>")
    if not rows:
        rows.append('<tr><td class="tx-center" colspan="9">(Cục Thuế không có dòng hàng hóa, dịch vụ)</td></tr>')

    rate_rows = "".join(
        f'<tr><td class="tx-center">{escape(r)}</td><td class="tx-center">{money(a)}</td>'
        f'<td class="tx-center">{money(t)}</td></tr>' for r, a, t in _rate_summary(inv, lines))

    def total(label, v):
        return (f'<tr><td class="tx-center">{escape(label)}</td>'
                f'<td class="tx-center" style="min-width: 200px; max-width: 300px">{v}</td></tr>')

    totals = "".join([
        total("Tổng tiền chưa thuế (Tổng cộng thành tiền chưa có thuế)", money(inv.get("tgtcthue"))),
        total("Tổng tiền thuế (Tổng cộng tiền thuế)", money(inv.get("tgtthue"))),
        total("Tổng tiền phí", money(inv.get("tgtphi"))),
        total("Tổng tiền chiết khấu thương mại", money(inv.get("ttcktmai"))),
        total("Tổng tiền thanh toán bằng số", money(inv.get("tgtttbso"))),
        total("Tổng tiền thanh toán bằng chữ", _txt(inv.get("tgtttbchu"))),
    ])
    # như trang của GDT: MCCQT nằm dưới dòng ngày (đặt cạnh Mẫu số/Ký hiệu thì 34 ký tự tràn lề phải)
    cqt = (f'<p class="day">MCCQT: {_txt(inv.get("mhdon"))}</p>' if inv.get("mhdon") else "")
    note = NOTE + ("<br>" + NOTE_SUMMARY if summary else "")

    return f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>Hóa Đơn Điện Tử</title><style>{css}</style></head>
<body>
<div class="main-page">
<div class="heading-content">
<div class="top-content">
<div style="width: 80px; min-height: 20px"></div>
<div class="code-content">
<b>Mẫu số: {_txt(inv.get("khmshdon"))}</b><br><b>Ký hiệu: {_txt(inv.get("khhdon"))}</b><br>
<b>Số: {_txt(inv.get("shdon"))}</b>
</div>
</div>
<div class="title-heading">
<h2 class="main-title">{escape(title)}</h2>
<div class="day"><p class="day">{_day(inv)}</p>{cqt}</div>
</div>
</div>
<div class="vip-divide"></div>
<div class="content-info">
<ul class="list-fill-out">
{''.join(seller)}
<li><div class="vip-divide" style="margin: 5px 0;"></div></li>
{''.join(buyer)}
</ul>
<table class="res-tb">
<thead style="text-align: center;"><tr>
<th class="tb-stt">STT</th><th class="tb-stt">Tính chất</th><th class="tb-thh">Tên hàng hóa, dịch vụ</th>
<th class="tb-dvt">Đơn vị tính</th><th class="tb-sl">Số lượng</th><th class="tb-dg">Đơn giá</th>
<th class="tb-dg">Chiết khấu</th><th class="tb-ts">Thuế suất</th><th class="tb-ttct">Thành tiền chưa có thuế GTGT</th>
</tr></thead>
<tbody>{''.join(rows)}</tbody>
</table>
<div class="table-horizontal-wrapper">
<div style="margin-right: 10;">
<table class="res-tb"><thead style="text-align: center"><tr>
<th>Thuế suất</th><th>Tổng tiền chưa thuế</th><th>Tổng tiền thuế</th></tr></thead>
<tbody>{rate_rows}</tbody></table>
</div>
<div style="flex: 1"><table class="res-tb"><tbody>{totals}</tbody></table></div>
</div>
</div>
<div class="vip-divide"></div>
<div class="fd-end"><p><i>{note}</i></p></div>
</div>
</body></html>
"""
