# pdf_providers/vnpt.py
"""
VNPT Invoice — MSTTCGP 0100684378.

Khác MISA/EasyInvoice ở 2 điểm (khảo sát 10/2026 trên HĐ thật K26TAN-2296483):

1. KHÔNG có PDF trên server. Nút "Tải file pdf" của cổng chạy html2pdf.js trên trình
   duyệt từ HTML xem trước → ta lấy cùng HTML đó và dựng PDF bằng Chromium (render.py).
   Bản gốc có chữ ký số chỉ là XML (đã có từ GDT).
2. Mỗi khách hàng lớn có CỔNG RIÊNG, không suy ra được từ MST người bán, và XML không
   ghi địa chỉ cổng (chỉ in trên hóa đơn: "Website tra cứu: ..."). → bảng SELLER_PORTALS.
   Người bán chưa có trong bảng → lỗi 'no_portal': HĐ nằm chờ, không tốn lượt thử, chạy
   lại khi bổ sung cổng (requeue --status no_source --mst-tcgp 0100684378).

Quy trình cổng dạng "SearchInvoicebycode" (đã kiểm: hoadon.petrolimex.com.vn):
  1. GET  /                      → __RequestVerificationToken trong form#SearchformByfkey
  2. GET  /Captcha/Show          → PNG 80x30, 4 chữ số, gắn cookie phiên → model g_80x30
  3. POST /SearchInvoicebycode/Index   token, tab=content1, strFkey (GIỮ dấu * cuối), captch
       → lỗi trong .errorbox; thành công: checkCode trong ajxCall4Portal...('<checkCode>')
  4. POST /SearchInvoicebycode/ajxPreview/  checkCode   → JSON {"str": HTML tự chứa}
  5. HTML → PDF (Chromium, tắt JS, chặn mạng)

Cổng chung HST (portal-hst.vnpt-invoice.com.vn, API gateway-hst) — dùng cho người bán
KHÔNG có trong SELLER_PORTALS. Chỉ chứa HĐ phát hành trên nền HST của VNPT (KHÔNG có HĐ
Petrolimex — khách hàng lớn chạy hệ thống VNPT riêng). Captcha trên trang chỉ kiểm ở trình
duyệt, API không đòi → không cần giải. Server tự trả PDF.
  GET  {api}/portal/key?key=<Fkey | MCCQT>          → content{id, fKey, ...} | err_code=1 (không thấy)
  POST {api}/portal/download-pdf  {ids:[id], fkey}  → content.data = PDF base64
       dự phòng: download-htmlv2 → content.view, rồi html-to-pdf {fkey, htmlView} → PDF thô
  {api} = /invoice/api/invoice (HĐ thường) | /pos/api/posinvoice (HĐ máy tính tiền, mã viết HOA;
          tra theo MCCQT: POST portal/find-by-mccqt {mccqt, totalPay})
  ⚠ Tra cứu đã kiểm (phản hồi "không thấy"); bước tải PDF đọc từ JS của cổng, CHƯA chạy với
    HĐ HST thật — PDF luôn được kiểm có đúng số HĐ nên sai cũng không lưu nhầm.
Người bán không có trong SELLER_PORTALS và HST cũng không thấy → 'no_portal' (nằm chờ).

Cổng dạng "<alias>-tt78.vnpt-invoice.com.vn" (đã kiểm 10/2026: vttphcm-tt78 = VNPT TP.HCM,
HĐ K26THA-6471438). Cùng phần mềm, cùng captcha với Petrolimex nhưng form khác và server CÓ PDF:
  1. GET  /                      → __RequestVerificationToken trong form#Searchform
  2. GET  /Captcha/Show          → PNG 80x30, 4 chữ số → g_80x30 (thử thật 13/13 đúng)
  3. POST /HomeNoLogin/SearchByFkey   token, isHomepage=true, strFkey, captch
       → captcha sai: về trang chủ, .errorbox "Mã xác thực không chính xác";
         thấy HĐ: checkCode trong ajxCall4Portal('<checkCode>', ...) (cố định theo HĐ);
         ⚠ KHÔNG thấy HĐ: server TREO, không trả lời (đã thử 60–120 s) → hết giờ = 'no_pdf'
  4. GET  /HomeNoLogin/downloadPDF?checkCode=&fkey=   → PDF (không cần cookie)
     GET  /Invoice/Download?checkCode=&fkey=&nameCus= → XML có chữ ký (kèm XSLT) → fetch_xml
Fkey của VNPT nằm ở thẻ <HDon><Fkey> (ngoài DLHDon, xml_parser chưa đọc) → nếu dict HĐ không có
mã thì đọc lại file XML theo xml_path (dict từ DB). Mail "Thông báo phát hành HDDT" ghi
"Mã tra cứu hóa đơn: ..." → invoice_from_link.
Nhiều người bán -tt78 KHÔNG ghi Fkey vào XML; "Mã tra cứu" in trên PDF là một trường khác của XML
(Golf Long Thành: TTKhac "Extra"; SW F&B CN2, Navigos: MCCQT — kiểm 23/10, MCCQT cũng tra được trên
cổng Golf) → khai báo "keys" trong SELLER_PORTALS. Cổng -tt78 chỉ có form tra theo Fkey (+ đăng nhập).

Mail Petrolimex ("Thông báo phát hành <tên người bán>", 26/10): link trang chủ hoadon.petrolimex.com.vn
+ mã tra cứu "7YZCACMAG*" (= Fkey, giữ dấu *). Mail không có số HĐ/MST người bán → dict HĐ chỉ có Fkey +
lookup_url; PDF khớp HĐ theo chữ trong PDF (mail_ingest._match_pdf_text). 65 mã khác nhau, 17 mã trùng
ma_tra_cuu của HĐ trong DB.

Mail cổng -tt78 (ACV Nội Bài han-tt78, Navigos navigos-tt78; kiểm 27/10) có link
"/Email/PdfDownload?token=..." → GET đúng URL đó trả PDF luôn, không captcha, không cần mã tra cứu
(thật 2/2). Link "/invoice/getinvoice?token=" và "/Email/EmailInvoiceView" cùng mail → bỏ qua.

Chưa làm: cổng tracuuhoadon.vnpt-invoice.com.vn.
"""
from __future__ import annotations

import base64
import binascii
import html
import io
import os
import re
import time
import unicodedata
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from . import register
from .base import PdfAdapter, PdfFetchError
from .common import (ROOT, check_pdf_is_invoice, is_pdf, link_params, new_session, request,
                     solve_captcha)
from .ocr_ddddocr import ocr_text

CAPTCHA_GROUP = "g_80x30"
CAPTCHA_TRIES = 3
# Cổng -tt78 đổi captcha từ 02/12/2026: 130x30, 6 ký tự chữ HOA + số (server không phân biệt
# hoa/thường — gửi chữ thường vẫn nhận). g_80x30 chỉ có charset 0-9 nên không đọc được nữa
# → dùng ddddocr cho riêng ảnh cỡ này; ảnh 80x30 (Petrolimex…) vẫn đi g_80x30 như cũ.
TT78_CAPTCHA_SIZE = (130, 30)
TT78_CAPTCHA_LEN = 6
TT78_CAPTCHA_DELAY = 2.0        # nghỉ giữa 2 lần thử captcha: cổng trả 429 nếu gửi liền ~10 request

# Cổng dạng SearchInvoicebycode (white-label VNPT cho khách hàng lớn)
PORTALS = {
    "petrolimex": "https://hoadon.petrolimex.com.vn",
    "vttphcm": "https://vttphcm-tt78.vnpt-invoice.com.vn",     # VNPT TP.HCM (cước viễn thông) — dạng -tt78
    "golflongthanh": "https://golflongthanh-tt78.vnpt-invoice.com.vn",
    "swfoodsbeveragescn2": "https://swfoodsbeveragescn2-tt78.vnpt-invoice.com.vn",
    "swfoodsbeverages": "https://swfoodsbeverages-tt78.vnpt-invoice.com.vn",
    "navigos": "https://navigos-tt78.vnpt-invoice.com.vn",
    "snp": "https://snp-tt78.vnpt-invoice.com.vn",                           # Tân Cảng Sài Gòn (SNP)
    "tancanglogistics": "https://tancanglogistics-tt78.vnpt-invoice.com.vn",
    "bureauveritashcm": "https://bureauveritashcm-tt78.vnpt-invoice.com.vn",
}

# Người bán → cổng. Khớp theo MST (chính xác, rồi MST công ty mẹ của chi nhánh "-001") hoặc tên
# người bán (chứa chuỗi, không phân biệt hoa thường).
# Bổ sung từ dòng "Website tra cứu" in trên hóa đơn của người bán đó.
# "keys": nơi lấy mã tra cứu khi XML không có Fkey (lấy cái ĐẦU TIÊN có giá trị, không thử lần lượt —
# cổng -tt78 treo 45 s với mã sai): tên trường TTKhac, hoặc "ma_cqt" (MCCQT). Mã in trên PDF
# ("Mã tra cứu: ...") đối chiếu với XML để biết là trường nào.
SELLER_PORTALS = [
    {"portal": "petrolimex", "mst": {"0300555450"}, "name_contains": "PETROLIMEX"},  # gồm CN -001 (KV II)
    {"portal": "vttphcm", "mst": {"0300954529"}},             # Viễn thông TP.HCM
    # Golf Long Thành: mã tra cứu = TTKhac "Extra" (R20260505-0079); HĐ không có Extra → MCCQT (thật 6/6)
    {"portal": "golflongthanh", "mst": {"3600718503"}, "keys": ("Extra", "ma_cqt")},
    # SW F&B chi nhánh 2 (CN 1 dùng BKAV): mã tra cứu in trên PDF = MCCQT (thật 6/6)
    {"portal": "swfoodsbeveragescn2", "mst": {"0313894637-002"}, "keys": ("ma_cqt",)},
    # SW F&B trụ sở (HĐ 2023): cổng riêng không có "cn2", mã = MCCQT (thật 3/3, 03/11)
    {"portal": "swfoodsbeverages", "mst": {"0313894637"}, "keys": ("ma_cqt",)},
    {"portal": "navigos", "mst": {"0304836029"}, "keys": ("ma_cqt",)},      # Navigos Group (thật 1/1)
    # 19/11: không có PDF/mail nào ghi cổng → dò tên miền -tt78 (tên không tồn tại = lỗi DNS), rồi tra thử
    # bằng MCCQT (XML không có Fkey). Tổng công ty Tân Cảng Sài Gòn — C26TCL, thật 2/2
    {"portal": "snp", "mst": {"0300514849"}, "keys": ("ma_cqt",)},
    # Đại lý Giao nhận Vận tải Xếp dỡ Tân Cảng (Tan Cang Logistics) — C26TTA/TTE/TTG, thật 4/4
    {"portal": "tancanglogistics", "mst": {"0304875444"}, "keys": ("ma_cqt",)},
    # Bureau Veritas Consumer Products Services VN — C26TBV/TAA, thật 5/5
    {"portal": "bureauveritashcm", "mst": {"0304046704"}, "keys": ("ma_cqt",)},
]

# 20/11: dò DNS <alias>-tt78 cho người bán VNPT còn thiếu PDF (tên viết liền, MST, host trong link mail),
# rồi tra thật bằng MCCQT — mỗi người bán ≥ 1 HĐ ra PDF. MST người bán → alias cổng.
TT78_SELLERS = {
    "0317860332": "google", "3603277021": "hyosungdn", "0302731422": "skfvn", "3600943234": "jeongsan",
    "3700145020": "becamex", "0315161593": "mailinhgroup", "3301622257": "vinatexphuhung",
    "0314071202": "vieclam24h", "0310959597": "tancanghiepluc", "0304791385": "cangphuoclong",
    "0313355963": "dimtutac_dongdu", "1100727545": "longhau", "3700226985": "golfpalmsongbe",
    "0313096162": "ministop", "0309532497": "tancangwarehousing", "3700785006": "icdsongthan",
    "3702420265": "yfybinhduong", "0100112451": "globaltosercohanoi",
    # 20/11 vòng 2: alias sinh tự động từ tên người bán (cụm từ liên tiếp, bỏ dấu), tra thật 1/1 mỗi người
    "0312290897": "grozbeckertvn", "0303012396": "vinhthanhdat", "0312016132": "indogunavina",
    "0311770883": "pharmacity", "3600890952": "hyosungvn", "0316884002": "rohlig",
    "0304896268": "congngheminhtam", "4201938996": "daithuanphanphoi", "0303436268": "dichvuachuan",
    "0313462725": "eufoodsaigon", "0317700184": "tamcuisine", "3702446760": "longgiang",
    # alias = MST
    **{m: m for m in (
        "1801719510", "3700881020", "1101744254", "3603054385", "3601025389", "0304170028", "0301055926",
        "0301745020", "0304413520", "1801314063", "2900677983", "3703100821", "3703243770", "068189009465",
        "0800285724", "3702746517", "0315288078", "1101801061", "1200506959", "1201571968", "1801148320",
        "2901908150", "3200228159", "0310367840", "3502260127", "4300896930", "3600430465", "3600525188",
        "3600723983", "3600905366", "0307551712", "3602806064", "3900378512", "3700773018", "0317329957",
        "0317204330", "0318888098", "0318987010", "0316341623", "044089007262", "3702325163",
        "3800335628")},  # 25/11 Sam Woon IND (bán ra của chính công ty), C26NSD/C26TID thật 4/4
}
# Lotte Mart (0304741634): mỗi siêu thị 1 cổng lottemart-<mã> → chọn theo ký hiệu HĐ (bỏ "C26", vd "MCA").
# Mã cổng dò DNS 3 chữ cái; ký hiệu ↔ siêu thị theo địa chỉ người bán trên XML.
LOTTE_SERIES = {
    "nsg": {"MAA", "MAB", "MBA", "MBB", "MHQ", "MMA", "MPA", "MPB"},   # Nam Sài Gòn + văn phòng (469 NHT)
    "dni": {"MCA", "MCB"},                    # Đồng Nai (Amata, Biên Hòa)
    "dng": {"MDA", "MDB"},                    # Đà Nẵng
    "nan": {"MEA"},                           # Nghệ An (Vinh)
    "btn": {"MGA", "MGB"},                    # Bình Thuận (Phan Thiết)
    "tnh": {"MIA"},                           # Tây Ninh
    "bdh": {"MKA"},                           # Ba Đình (Lotte Hà Nội, Liễu Giai)
    "vtu": {"MLA"},                           # Vũng Tàu
    "cto": {"MNA"},                           # Cần Thơ
    "ntg": {"MQA", "MSA"},                    # Nha Trang
    "bdg": {"MRA"},                           # Bình Dương
}
for _code, _series in LOTTE_SERIES.items():
    PORTALS[f"lottemart-{_code}"] = f"https://lottemart-{_code}-tt78.vnpt-invoice.com.vn"
    SELLER_PORTALS.append({"portal": f"lottemart-{_code}", "mst": {"0304741634"}, "series": _series,
                           "keys": ("ma_cqt",)})
# ký hiệu Lotte chưa gặp → cổng trụ sở (Nam Sài Gòn); đứng sau các dòng có "series"
SELLER_PORTALS.append({"portal": "lottemart-nsg", "mst": {"0304741634"}, "keys": ("ma_cqt",)})
for _mst, _alias in TT78_SELLERS.items():
    PORTALS.setdefault(_alias, f"https://{_alias}-tt78.vnpt-invoice.com.vn")
    SELLER_PORTALS.append({"portal": _alias, "mst": {_mst}, "keys": ("ma_cqt",)})

_TOKEN_RE = r'id="{form_id}".*?name="__RequestVerificationToken" type="hidden" value="([^"]+)"'
_ERRORBOX_RE = re.compile(r'class="errorbox">.*?/>\s*(.*?)<', re.S)
_CHECKCODE_RE = re.compile(r"ajxCall4Portal\w*\('([^']+)'")

# Cổng mẫu TT78 riêng của từng khách hàng VNPT
_TT78_HOST_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*-tt78\.vnpt-invoice\.com\.vn$")   # có cả "dimtutac_dongdu-tt78"
# Tên miền riêng của người bán trỏ về cổng -tt78 (link trong mail chỉ là trang chủ + "Mã tra cứu nhanh").
# ACV Nội Bài: mail 2023 có link PdfDownload han-tt78 đã hết hạn (trả trang "Nhập tổng tiền"), nhưng
# mã tra cứu nhanh (= Fkey) vẫn tra được trên han-tt78 (thật 1/1, 27/10).
LINK_HOST_PORTALS = {
    "invoice-noibai.vietnamairport.vn": "https://han-tt78.vnpt-invoice.com.vn",
}
TT78_SEARCH_TIMEOUT = 45          # HĐ có: < 1 s; không có: server treo → hết giờ = không thấy
_CODE_CACHE_MAX = 200
# "Mã tra cứu hóa đơn: HCM10013369202609" (mail "Thông báo phát hành HDDT")
_MAIL_CODE_RE = re.compile(r"(?:m[ãa]\s*tra\s*c[ứu]u(?:\s*h[óo]a\s*[đd][ơo]n)?|fkey)\s*[:：]\s*"
                           r"([A-Za-z0-9][A-Za-z0-9_\-\*\.]{4,59})", re.I)
# "Hóa đơn của khách hàng có số 06471438 thuộc mẫu 1/023 và serial K26THA"
_MAIL_INV_RE = re.compile(r"s[ốo]\s+0*(\d+)\s+thu[ộo]c\s+m[ẫa]u\s+(\d)/\S*\s+v[àa]\s+serial\s+([A-Z0-9]{6})", re.I)
_BARE_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-\*\.]{4,59}$")


def _is_tt78(base: str | None) -> bool:
    return bool(base) and bool(_TT78_HOST_RE.match((urlsplit(base).hostname or "").lower()))


def _portal_by_host(host: str | None) -> str | None:
    """Cổng riêng (không phải -tt78) trong PORTALS có tên miền `host`, vd hoadon.petrolimex.com.vn."""
    host = (host or "").lower()
    for base in PORTALS.values():
        if host and not _is_tt78(base) and urlsplit(base).hostname == host:
            return base
    return None


def _root_fkey(invoice: dict) -> str:
    """Fkey VNPT ở <HDon><Fkey> (ngoài DLHDon, xml_parser không đọc) → đọc lại file XML đã lưu."""
    path = invoice.get("xml_path")
    if not path:
        return ""
    p = Path(path)
    if not p.is_absolute():               # DB lưu đường dẫn tương đối theo INVOICE_OUTPUT_DIR
        p = Path(os.getenv("INVOICE_OUTPUT_DIR") or ROOT / "output") / p
    try:
        data = p.read_bytes()
    except OSError:
        return ""
    m = re.search(rb"<Fkey>\s*([^<\s]+)\s*</Fkey>", data)
    return m.group(1).decode("utf-8", "replace") if m else ""

HST_GATEWAY = "https://gateway-hst.vnpt-invoice.com.vn"
HST_PORTAL = "https://portal-hst.vnpt-invoice.com.vn"
_HST_HEADERS = {"app": "portal", "Accept": "application/json, text/plain, */*",
                "Origin": HST_PORTAL, "Referer": f"{HST_PORTAL}/"}

_MSG_CAPTCHA = ("mã xác thực không chính xác", "vui lòng nhập mã xác thực", "mã xác nhận không đúng")
_MSG_NOT_FOUND = ("không tìm thấy hóa đơn", "không tồn tại")


def _norm(s: str) -> str:
    # Các cổng viết "hóa"/"hoá" khác nhau → chuẩn hóa NFC + bỏ dấu thanh vị trí khác
    s = unicodedata.normalize("NFC", html.unescape(s)).lower()
    return s.replace("hoá", "hóa")


class _WrongCaptcha(Exception):
    pass


def _read_captcha(img: bytes) -> str:
    """4 chữ số, hoặc _WrongCaptcha (model không chắc / đọc lệch) → lấy captcha mới, không gửi bừa."""
    try:
        answer = solve_captcha(img, CAPTCHA_GROUP, min_conf=0.9)
    except PdfFetchError as e:
        if e.kind != "captcha":
            raise
        raise _WrongCaptcha(str(e)) from e
    if not (len(answer) == 4 and answer.isdigit()):
        raise _WrongCaptcha(f"model đọc {answer!r}, captcha VNPT là 4 chữ số")
    return answer


def _captcha_size(img: bytes):
    from PIL import Image
    try:
        with Image.open(io.BytesIO(img)) as im:
            return im.size
    except Exception:  # noqa: BLE001  ảnh giả trong test / ảnh hỏng → đi đường cũ
        return None


def _read_tt78_captcha(img: bytes) -> str:
    """Captcha cổng -tt78: ảnh 130x30 (6 ký tự chữ HOA + số) đọc bằng ddddocr; ảnh khác → g_80x30."""
    if _captcha_size(img) != TT78_CAPTCHA_SIZE:
        return _read_captcha(img)
    text = re.sub(r"[^A-Za-z0-9]", "", ocr_text(img)).upper()
    if len(text) != TT78_CAPTCHA_LEN:
        raise _WrongCaptcha(f"ddddocr đọc {text!r}, captcha -tt78 là {TT78_CAPTCHA_LEN} ký tự chữ+số")
    return text


class VnptAdapter(PdfAdapter):
    source_id = "vnpt"
    name = "VNPT Invoice"
    mst_tcgp = ("0100684378",)
    # link mail: cổng <alias>-tt78 và cổng riêng dạng SearchInvoicebycode (PORTALS, vd Petrolimex)
    hosts = ("vnpt-invoice.com.vn", "hoadon.petrolimex.com.vn", *LINK_HOST_PORTALS)

    def __init__(self):
        self._codes: dict = {}            # (cổng, Fkey) → checkCode: fetch_xml + fetch_pdf chỉ giải 1 captcha

    @staticmethod
    def seller_rule(invoice: dict) -> dict | None:
        """Dòng SELLER_PORTALS của người bán: MST chính xác > MST công ty mẹ (chi nhánh -00x) > tên."""
        mst = (invoice.get("nbmst") or "").strip()
        parent = mst.split("-")[0]
        name = (invoice.get("nbten") or "").upper()
        series = str(invoice.get("khhdon") or "")[3:].upper()     # "C26MCA" → "MCA"
        ok_series = lambda r: "series" not in r or series in r["series"]   # noqa: E731
        tests = (lambda r: ok_series(r) and bool(mst) and mst in r.get("mst", ()),
                 lambda r: ok_series(r) and bool(parent) and parent != mst and parent in r.get("mst", ()),
                 lambda r: bool(r.get("name_contains")) and r["name_contains"] in name)
        for test in tests:
            for rule in SELLER_PORTALS:
                if test(rule):
                    return rule
        return None

    @classmethod
    def portal_for(cls, invoice: dict) -> str | None:
        rule = cls.seller_rule(invoice)
        if rule:
            return PORTALS[rule["portal"]]
        url = (invoice.get("lookup_url") or "").strip()   # link lấy từ mail
        if _is_tt78(url):
            return f"https://{urlsplit(url).hostname.lower()}"
        return _portal_by_host(urlsplit(url).hostname)

    @classmethod
    def fkey(cls, invoice: dict) -> str:
        tt_khac = invoice.get("tt_khac") or {}
        key = (tt_khac.get("Fkey") or tt_khac.get("FKey") or invoice.get("ma_tra_cuu") or "").strip()
        key = key or _root_fkey(invoice)
        if key:
            return key
        for src in (cls.seller_rule(invoice) or {}).get("keys", ()):   # mã riêng của người bán
            val = str((invoice.get(src) if src == "ma_cqt" else tt_khac.get(src)) or "").strip()
            if val:
                return val
        return ""

    def invoice_from_link(self, url: str, code, mail_text: str):
        """
        Mail VNPT: link trang chủ cổng <alias>-tt78.vnpt-invoice.com.vn + "Mã tra cứu hóa đơn: <Fkey>"
        (+ "có số 06471438 thuộc mẫu 1/023 và serial K26THA"). Chỉ đọc chuỗi, không mở link.
        Cổng riêng trong PORTALS (Petrolimex): link trang chủ + mã tra cứu (Fkey) → tra form SearchInvoicebycode.
        Cổng VNPT khác (HST, tracuuhoadon...) hoặc không có mã → None.
        """
        host = (urlsplit(url).hostname or "").lower()
        if _TT78_HOST_RE.match(host) and urlsplit(url).path.rstrip("/").lower() == "/email/pdfdownload":
            token = link_params(url).get("token")         # link "Tải PDF" trong mail: tải thẳng, không captcha
            return {"email_pdf_token": token, "lookup_url": f"https://{host}"} if token else None
        if _TT78_HOST_RE.match(host):
            base = f"https://{host}"
        elif host in LINK_HOST_PORTALS:
            base = LINK_HOST_PORTALS[host]
        else:
            base = _portal_by_host(host)
            if not base:
                return None
        params = link_params(url)
        key = (code or params.get("fkey") or params.get("strfkey") or "").strip()
        if not key:
            m = _MAIL_CODE_RE.search(mail_text or "")
            if m:
                key = m.group(1).strip(".-")
            else:                             # process_links: dòng 1 = tiêu đề, sau đó mỗi dòng 1 mã
                bare = [ln.strip() for ln in (mail_text or "").splitlines()[1:]
                        if _BARE_CODE_RE.match(ln.strip()) and not ln.strip().isalpha()]
                key = bare[0] if len(bare) == 1 else ""
        if not key:
            return None
        inv = {"ma_tra_cuu": key, "tt_khac": {"Fkey": key}, "lookup_url": base}
        msts = [m for r in SELLER_PORTALS if PORTALS[r["portal"]] == base for m in r.get("mst", ())]
        # Petrolimex: mail của cả công ty mẹ lẫn chi nhánh -001 → không đoán MST, khớp theo chữ trong PDF
        if len(msts) == 1 and _is_tt78(base):
            inv["nbmst"] = msts[0]
        m = _MAIL_INV_RE.search(mail_text or "")
        if m:
            inv.update(shdon=int(m.group(1)), khmshdon=int(m.group(2)), khhdon=m.group(3).upper())
        return inv

    def fetch_pdf(self, invoice: dict) -> bytes:
        if invoice.get("email_pdf_token"):
            return self._email_pdf(invoice)
        fkey = self.fkey(invoice)
        ma_cqt = (invoice.get("ma_cqt") or "").strip()
        if not fkey and not ma_cqt:
            raise PdfFetchError("XML không có Fkey/MCCQT (mã tra cứu VNPT)", "no_code")
        base = self.portal_for(invoice)
        if not base:
            pdf = self._hst_fetch(invoice, fkey, ma_cqt)
            if pdf is None:
                raise PdfFetchError(
                    f"Cổng chung VNPT HST không có HĐ của người bán {invoice.get('nbmst')} "
                    f"({invoice.get('nbten') or '?'}) — người bán dùng cổng riêng: bổ sung vào "
                    f"SELLER_PORTALS trong pdf_providers/vnpt.py (xem 'Website tra cứu' trên hóa đơn)",
                    "no_portal")
            return pdf
        if not fkey:
            raise PdfFetchError("Cổng riêng VNPT chỉ tra theo Fkey, XML không có Fkey", "no_code")
        if _is_tt78(base):
            return self._tt78_pdf(base, fkey, invoice)
        for attempt in range(1, CAPTCHA_TRIES + 1):
            try:
                check_code = self._search(base, fkey)
                break
            except _WrongCaptcha:
                if attempt == CAPTCHA_TRIES:
                    raise PdfFetchError(f"VNPT từ chối captcha {CAPTCHA_TRIES} lần", "captcha")
        return self._render(base, check_code, invoice)

    def _search(self, base: str, fkey: str) -> str:
        s = new_session()                       # captcha gắn cookie phiên
        page = request(s, "GET", f"{base}/")
        m = re.search(_TOKEN_RE.format(form_id="SearchformByfkey"), page.text, re.S)
        if not m:
            raise PdfFetchError(f"Không thấy form tra cứu theo Fkey trên {base}", "server")
        img = request(s, "GET", f"{base}/Captcha/Show", headers={"Referer": f"{base}/"})
        answer = _read_captcha(img.content)
        r = request(s, "POST", f"{base}/SearchInvoicebycode/Index",
                    data={"__RequestVerificationToken": m.group(1), "tab": "content1",
                          "strFkey": fkey, "captch": answer},
                    headers={"Referer": f"{base}/", "Origin": base})
        err = _ERRORBOX_RE.search(r.text)
        msg = _norm(err.group(1).strip()) if err else ""
        if any(k in msg for k in _MSG_CAPTCHA):
            raise _WrongCaptcha(msg)
        if any(k in msg for k in _MSG_NOT_FOUND):
            raise PdfFetchError(f"VNPT không tìm thấy HĐ với Fkey {fkey}", "no_pdf")
        codes = list(dict.fromkeys(_CHECKCODE_RE.findall(r.text)))
        if not codes:
            raise PdfFetchError(f"Trang kết quả VNPT không có checkCode ({msg or 'không có thông báo'})",
                                "bad_content")
        return codes[0]

    def _render(self, base: str, check_code: str, invoice: dict) -> bytes:
        from .render import html_to_pdf
        s = new_session()                       # checkCode dùng như token, không cần cookie
        r = request(s, "POST", f"{base}/SearchInvoicebycode/ajxPreview/",
                    data={"checkCode": check_code},
                    headers={"X-Requested-With": "XMLHttpRequest",
                             "Referer": f"{base}/SearchInvoicebycode/Index"})
        try:
            body = r.json()["str"]
        except (ValueError, KeyError, TypeError) as e:
            raise PdfFetchError(f"VNPT ajxPreview không trả HTML hóa đơn (HTTP {r.status_code})",
                                "bad_content") from e
        pdf = html_to_pdf(body, base=f"{base}/")
        if not is_pdf(pdf):
            raise PdfFetchError("Chromium dựng ra PDF rỗng", "bad_content")
        check_pdf_is_invoice(pdf, invoice)
        return pdf

    # ------------------------------------------------------------------
    # Cổng <alias>-tt78 (server có PDF và XML)
    # ------------------------------------------------------------------
    def fetch_xml(self, invoice: dict) -> bytes:
        """XML có chữ ký từ cổng -tt78 — có ích cho HĐ hthdon=2 (Thuế không có XML)."""
        base, fkey = self.portal_for(invoice), self.fkey(invoice)
        if not _is_tt78(base):
            raise PdfFetchError("Chỉ cổng VNPT -tt78 cho tải XML", "no_portal")
        if not fkey:
            raise PdfFetchError("Không có Fkey (mã tra cứu VNPT)", "no_code")
        r = request(new_session(), "GET", f"{base}/Invoice/Download",
                    params={"checkCode": self._tt78_check_code(base, fkey), "fkey": fkey, "nameCus": ""},
                    headers={"Referer": f"{base}/HomeNoLogin/SearchByFkey"})
        data = r.content or b""
        head = data[:20000]
        if b"<HDon" not in head or b"<DLHDon" not in head:
            raise PdfFetchError(f"VNPT {base} trả không phải XML hóa đơn (HTTP {r.status_code})", "bad_content")
        m = re.search(rb"<SHDon>\s*0*(\d+)\s*</SHDon>", head)
        shdon = str(invoice.get("shdon") or "").strip().lstrip("0")
        if shdon and (not m or m.group(1).decode() != shdon):
            raise PdfFetchError(f"XML tải về không phải HĐ số {shdon}", "bad_content")
        return data

    def _email_pdf(self, invoice: dict) -> bytes:
        base = (invoice.get("lookup_url") or "").rstrip("/")
        if not _is_tt78(base):
            raise PdfFetchError("Link PdfDownload chỉ nhận cổng VNPT -tt78", "no_portal")
        r = request(new_session(), "GET", f"{base}/Email/PdfDownload",
                    params={"token": invoice["email_pdf_token"]})
        if not is_pdf(r.content):
            raise PdfFetchError(f"VNPT {base} PdfDownload trả không phải PDF (HTTP {r.status_code})", "no_pdf")
        check_pdf_is_invoice(r.content, invoice)
        return r.content

    def _tt78_pdf(self, base: str, fkey: str, invoice: dict) -> bytes:
        r = request(new_session(), "GET", f"{base}/HomeNoLogin/downloadPDF",
                    params={"checkCode": self._tt78_check_code(base, fkey), "fkey": fkey},
                    headers={"Referer": f"{base}/HomeNoLogin/SearchByFkey"})
        if not is_pdf(r.content):
            raise PdfFetchError(f"VNPT {base} downloadPDF trả không phải PDF (HTTP {r.status_code})",
                                "bad_content")
        check_pdf_is_invoice(r.content, invoice)
        return r.content

    def _tt78_check_code(self, base: str, fkey: str) -> str:
        key = (base, fkey)
        if key not in self._codes:
            for attempt in range(1, CAPTCHA_TRIES + 1):
                try:
                    code = self._tt78_search(base, fkey)
                    break
                except _WrongCaptcha:
                    if attempt == CAPTCHA_TRIES:
                        raise PdfFetchError(f"VNPT từ chối captcha {CAPTCHA_TRIES} lần", "captcha")
                    time.sleep(TT78_CAPTCHA_DELAY)
            if len(self._codes) >= _CODE_CACHE_MAX:
                self._codes.clear()
            self._codes[key] = code
        return self._codes[key]

    def _tt78_search(self, base: str, fkey: str) -> str:
        s = new_session()                       # captcha gắn cookie phiên
        page = request(s, "GET", f"{base}/")
        m = re.search(_TOKEN_RE.format(form_id="Searchform"), page.text, re.S)
        if not m:
            raise PdfFetchError(f"Không thấy form tra cứu theo Fkey trên {base}", "server")
        img = request(s, "GET", f"{base}/Captcha/Show", headers={"Referer": f"{base}/"})
        answer = _read_tt78_captcha(img.content)
        try:
            r = request(s, "POST", f"{base}/HomeNoLogin/SearchByFkey",
                        data={"__RequestVerificationToken": m.group(1), "isHomepage": "true",
                              "strFkey": fkey, "captch": answer},
                        headers={"Referer": f"{base}/", "Origin": base}, timeout=TT78_SEARCH_TIMEOUT)
        except PdfFetchError as e:
            if e.kind == "network" and str(e).startswith("Timeout"):
                # Trang chủ + captcha vừa trả bình thường; cổng -tt78 treo khi Fkey không có HĐ
                raise PdfFetchError(f"VNPT {base} không trả lời với Fkey {fkey} "
                                    f"(cổng treo khi không tìm thấy HĐ)", "no_pdf") from e
            raise
        err = _ERRORBOX_RE.search(r.text)
        msg = _norm(err.group(1).strip()) if err else ""
        if any(k in msg for k in _MSG_CAPTCHA):
            raise _WrongCaptcha(msg)
        if any(k in msg for k in _MSG_NOT_FOUND):
            raise PdfFetchError(f"VNPT không tìm thấy HĐ với Fkey {fkey}", "no_pdf")
        codes = list(dict.fromkeys(_CHECKCODE_RE.findall(r.text)))
        if not codes:
            raise PdfFetchError(f"Trang kết quả VNPT không có checkCode ({msg or 'không có thông báo'})",
                                "bad_content")
        return html.unescape(codes[0])

    # ------------------------------------------------------------------
    # Cổng chung HST (không captcha phía server, server tự trả PDF)
    # ------------------------------------------------------------------
    @staticmethod
    def _is_mtt(invoice: dict) -> bool:
        return str(invoice.get("sub_type", "")).endswith("-mtt") or invoice.get("loai_hd") == "MTT"

    def _hst_fetch(self, invoice: dict, fkey: str, ma_cqt: str):
        """PDF từ cổng HST, hoặc None nếu HST không có hóa đơn này."""
        mtt = self._is_mtt(invoice)
        api = HST_GATEWAY + ("/pos/api/posinvoice" if mtt else "/invoice/api/invoice")
        s = new_session()
        if fkey or not mtt:
            key = fkey or ma_cqt
            r = request(s, "GET", f"{api}/portal/key", headers=_HST_HEADERS,
                        params={"key": key.upper() if mtt else key})
        else:
            total = invoice.get("tong_tien")
            if isinstance(total, Decimal):
                total = int(total) if total == total.to_integral_value() else float(total)
            r = request(s, "POST", f"{api}/portal/find-by-mccqt", headers=_HST_HEADERS,
                        json={"mccqt": ma_cqt, "totalPay": total})
        found = self._hst_content(r)
        if found is None:
            return None
        body = {"ids": [found.get("id")], "fkey": found.get("fKey") or fkey}
        pdf = self._hst_pdf(s, api, body)
        check_pdf_is_invoice(pdf, invoice)
        return pdf

    @staticmethod
    def _hst_content(r):
        try:
            js = r.json()
        except ValueError as e:
            raise PdfFetchError(f"VNPT HST trả không phải JSON (HTTP {r.status_code})", "bad_content") from e
        content = js.get("content") if isinstance(js, dict) else None
        if str(js.get("err_code")) != "0" or not content:
            return None                                    # "Không tìm thấy hóa đơn"
        if isinstance(content, list):
            content = content[0]
        return content if isinstance(content, dict) and content.get("id") is not None else None

    @staticmethod
    def _hst_pdf(s, api: str, body: dict) -> bytes:
        r = request(s, "POST", f"{api}/portal/download-pdf", headers=_HST_HEADERS, json=body)
        pdf = None
        try:
            data = (r.json().get("content") or {}).get("data")
            pdf = base64.b64decode(data) if data else None
        except (ValueError, AttributeError, binascii.Error):
            pdf = None
        if not is_pdf(pdf):                                # dự phòng: HTML → PDF ở server
            r1 = request(s, "POST", f"{api}/portal/download-htmlv2", headers=_HST_HEADERS, json=body)
            try:
                view = r1.json()["content"]["view"]
            except (ValueError, KeyError, TypeError) as e:
                raise PdfFetchError("VNPT HST không trả PDF lẫn HTML hóa đơn", "bad_content") from e
            r2 = request(s, "POST", f"{api}/portal/html-to-pdf", headers=_HST_HEADERS,
                         json={"fkey": body["fkey"], "htmlView": view})
            pdf = r2.content
        if not is_pdf(pdf):
            raise PdfFetchError("VNPT HST trả nội dung không phải PDF", "bad_content")
        return pdf


register(VnptAdapter())
