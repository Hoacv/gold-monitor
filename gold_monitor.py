"""
gold_monitor.py — Daily gold-to-stock conversion monitor
Checks market conditions against the revised strategy thresholds,
then generates a Vietnamese-language briefing via Claude API.
"""

import sys
import io
import os

# Must be set before importing yfinance/curl_cffi — disables SSL cert check system-wide
os.environ["CURL_CA_BUNDLE"] = ""
os.environ["REQUESTS_CA_BUNDLE"] = ""

import ssl
ssl._create_default_https_context = ssl._create_unverified_context  # noqa: S501

import requests
import urllib3
import httpx
from curl_cffi import requests as curl_requests
import yfinance as yf
import anthropic
from datetime import date, datetime
import warnings
warnings.filterwarnings("ignore")

# Suppress SSL warnings
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Monkey-patch requests.Session so libraries like vnstock also skip SSL verification
_orig_request = requests.Session.request
def _no_verify_request(self, method, url, **kwargs):
    kwargs.setdefault("verify", False)
    return _orig_request(self, method, url, **kwargs)
requests.Session.request = _no_verify_request  # noqa: S501

# curl_cffi session for yfinance (yfinance 1.3+ uses curl_cffi internally)
_CURL_SESSION = curl_requests.Session(verify=False, impersonate="chrome110")

# requests session for frankfurter.app
_SESSION = requests.Session()
_SESSION.verify = False

# Force UTF-8 output for Windows console
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

# ─── Strategy thresholds ───────────────────────────────────────────────────────
STOP_LOSS_VND   = 155_000_000   # < 155M VND/luong → ban 30% ngay
STOP_LOSS_XAU   = 4_200         # XAU < $4,200      → ban 30% ngay
SELL_STEP2_VND  = 163_000_000   # >= 163M VND/luong → thuc hien buoc 2
SELL_STEP2_XAU  = 4_600         # XAU >= $4,600
DEADLINE        = date(2026, 6, 30)

VN_T1 = 1_900   # DCA tranche 1: VN-Index <= 1,900
VN_T2 = 1_860   # DCA tranche 2
VN_T3 = 1_820   # DCA tranche 3

E1VFVN30_BUY = 36_000   # VND/unit
MBB_BUY      = 26_000   # VND/share
REE_BUY      = 62_000   # VND/share

LUONG_OZ     = 37.5 / 31.1035  # 1 luong in troy oz
TOTAL_LUONG  = 9.3             # current gold holdings

SYSTEM_PROMPT = """Bạn là chuyên gia tư vấn đầu tư tài chính với chuyên môn về thị trường vàng và chứng khoán Việt Nam.

Chiến lược của nhà đầu tư:
- Đang nắm giữ 9.3 lượng Vàng 9999 (phi SJC), hiện tại ~163.5 triệu VND/lượng
- Mục tiêu: chuyển đổi sang danh mục cổ phiếu VN khi điều kiện thị trường thuận lợi
- Xúc tác chính: FTSE nâng hạng thị trường Việt Nam ngày 21/9/2026

Kế hoạch 6 bước:
1. Bán 1.4 lượng (15%) — khi đạt điều kiện bán (Bước 2)
2. Bán 4.2 lượng (45%) — khi XAU/USD >= $4,600 VÀ VN-Index đang tích lũy
3. Bán 2.3 lượng (25%) — khi XAU/USD >= $5,000 (đỉnh cao)
4. Giữ 1.4 lượng (15%) — dự phòng dài hạn
5. Hạn chót Bước 2: bán trước 30/6/2026 dù giá nào
6. Cắt lỗ: nếu giá < 155M VND/lượng HOẶC XAU < $4,200 → bán 30% ngay

Phân bổ danh mục sau khi bán:
- E1VFVN30 ETF: 22%
- FUEVFVND ETF:  8%
- MBB (ngân hàng): 20%
- REE (năng lượng): 20%
- Tiền mặt tiết kiệm: 23% (6% lãi suất)
- Quỹ trái phiếu: 7% (lợi suất 7-8%)

DCA vào cổ phiếu:
- Tranche 1: VN-Index <= 1,900
- Tranche 2: VN-Index <= 1,860
- Tranche 3: VN-Index <= 1,820
- Giá mua mục tiêu: E1VFVN30 <= 36,000 VND; MBB <= 26,000 VND; REE <= 62,000 VND

Chi phí giao dịch ước tính: ~16.8M VND khi bán 5.6 lượng (spread 3M VND/lượng)

Hãy trả lời bằng tiếng Việt, súc tích, thực tế và đưa ra khuyến nghị hành động cụ thể dựa trên dữ liệu thị trường được cung cấp."""


def fetch_market_data() -> dict:
    """Fetch all required market data; returns a dict with prices or None on failure."""
    data = {}

    def _yf_close(symbol: str) -> float | None:
        try:
            ticker = yf.Ticker(symbol, session=_CURL_SESSION)
            hist = ticker.history(period="5d")
            if not hist.empty:
                return float(hist["Close"].dropna().iloc[-1])
        except Exception:
            pass
        return None

    # XAU/USD — gold futures
    xau = _yf_close("GC=F")
    data["xau_usd"] = round(xau, 2) if xau else None

    # USD/VND — frankfurter.app (free, no key needed)
    try:
        resp = _SESSION.get(
            "https://api.frankfurter.app/latest",
            params={"from": "USD", "to": "VND"},
            timeout=10,
        )
        resp.raise_for_status()
        data["usd_vnd"] = resp.json()["rates"]["VND"]
    except Exception as e:
        data["usd_vnd"] = None
        data["fx_error"] = str(e)

    # VND gold price per luong
    if data.get("xau_usd") and data.get("usd_vnd"):
        data["vnd_per_luong"] = int(data["xau_usd"] * data["usd_vnd"] * LUONG_OZ)
    else:
        data["vnd_per_luong"] = None

    # VN-Index — try vnstock (VCI source) first, fallback to Yahoo Finance
    vni = None
    try:
        from vnstock.api.quote import Quote as VNQuote
        q = VNQuote(symbol="VNINDEX", source="VCI")
        today_str = date.today().strftime("%Y-%m-%d")
        week_ago = (date.today().replace(day=max(1, date.today().day - 7))).strftime("%Y-%m-%d")
        h = q.history(start=week_ago, end=today_str, interval="1D")
        if h is not None and not h.empty and "close" in h.columns:
            vni = float(h["close"].dropna().iloc[-1])
    except Exception:
        vni = None
    if vni is None:
        vni = _yf_close("^VNINDEX")
    data["vn_index"] = round(vni, 2) if vni else None

    mbb = _yf_close("MBB.VN")
    data["mbb"] = round(mbb, 0) if mbb else None

    ree = _yf_close("REE.VN")
    data["ree"] = round(ree, 0) if ree else None

    e1v = _yf_close("E1VFVN30.VN")
    data["e1vfvn30"] = round(e1v, 0) if e1v else None

    return data


def evaluate_conditions(data: dict) -> dict:
    """Evaluate all strategy conditions against fetched data."""
    today = date.today()
    xau = data.get("xau_usd")
    vnd = data.get("vnd_per_luong")
    vni = data.get("vn_index")
    mbb = data.get("mbb")
    ree = data.get("ree")
    e1v = data.get("e1vfvn30")

    days_to_deadline = (DEADLINE - today).days

    conditions = {
        "stop_loss_triggered":  (xau is not None and xau < STOP_LOSS_XAU) or
                                 (vnd is not None and vnd < STOP_LOSS_VND),
        "sell_step2_xau":       xau is not None and xau >= SELL_STEP2_XAU,
        "sell_step2_vnd":       vnd is not None and vnd >= SELL_STEP2_VND,
        "deadline_passed":      today >= DEADLINE,
        "deadline_urgent":      0 <= days_to_deadline <= 30,
        "days_to_deadline":     days_to_deadline,
        "vni_dca_t1":           vni is not None and vni <= VN_T1,
        "vni_dca_t2":           vni is not None and vni <= VN_T2,
        "vni_dca_t3":           vni is not None and vni <= VN_T3,
        "mbb_at_target":        mbb is not None and mbb <= MBB_BUY,
        "ree_at_target":        ree is not None and ree <= REE_BUY,
        "e1v_at_target":        e1v is not None and e1v <= E1VFVN30_BUY,
    }

    # Overall sell signal for Step 2
    conditions["sell_step2_signal"] = (
        conditions["sell_step2_xau"] and conditions["sell_step2_vnd"]
    )

    # Urgency level
    if conditions["stop_loss_triggered"]:
        conditions["urgency"] = "KHAN_CAP_CAT_LO"
    elif conditions["deadline_passed"]:
        conditions["urgency"] = "QUA_HAN_CHOT_BAN"
    elif conditions["sell_step2_signal"]:
        conditions["urgency"] = "DIEU_KIEN_BAN_DAT"
    elif conditions["deadline_urgent"]:
        conditions["urgency"] = "TIEP_CAN_HAN_CHOT"
    else:
        conditions["urgency"] = "THEO_DOI_THUONG"

    return conditions


def format_vnd(amount: int | None) -> str:
    if amount is None:
        return "N/A"
    return f"{amount/1_000_000:.1f}M VND"


def build_user_message(data: dict, conds: dict) -> str:
    today = datetime.now().strftime("%d/%m/%Y %H:%M")
    xau = data.get("xau_usd")
    vnd = data.get("vnd_per_luong")
    usd_vnd = data.get("usd_vnd")
    vni = data.get("vn_index")
    mbb = data.get("mbb")
    ree = data.get("ree")
    e1v = data.get("e1vfvn30")

    lines = [
        f"Báo cáo thị trường ngày {today}",
        "",
        "=== GIÁ THỊ TRƯỜNG ===",
        f"XAU/USD:         ${xau:,.2f}/oz" if xau else "XAU/USD:         Không lấy được dữ liệu",
        f"USD/VND:         {usd_vnd:,.0f}" if usd_vnd else "USD/VND:         Không lấy được dữ liệu",
        f"Vàng 9999 ước:   {format_vnd(vnd)}/lượng" if vnd else "Vàng 9999 ước:   Không tính được",
        f"VN-Index:        {vni:,.2f}" if vni else "VN-Index:        Không lấy được dữ liệu",
        f"MBB:             {mbb:,.0f} VND" if mbb else "MBB:             Không lấy được dữ liệu",
        f"REE:             {ree:,.0f} VND" if ree else "REE:             Không lấy được dữ liệu",
        f"E1VFVN30:        {e1v:,.0f} VND" if e1v else "E1VFVN30:        Không lấy được dữ liệu",
        "",
        "=== KIỂM TRA ĐIỀU KIỆN CHIẾN LƯỢC ===",
        f"[{'X' if conds['stop_loss_triggered'] else ' '}] CẮT LỖ: XAU < $4,200 HOẶC Vàng < 155M VND",
        f"[{'X' if conds['sell_step2_xau'] else ' '}] XAU/USD >= $4,600 (Bước 2)",
        f"[{'X' if conds['sell_step2_vnd'] else ' '}] Vàng >= 163M VND/lượng (Bước 2)",
        f"[{'X' if conds['sell_step2_signal'] else ' '}] ĐẦY ĐỦ ĐIỀU KIỆN BÁN BƯỚC 2",
        f"[{'X' if conds['deadline_passed'] else ' '}] ĐÃ QUA HẠN CHÓT 30/6/2026",
        f"[{'X' if conds['deadline_urgent'] else ' '}] GẦN HẠN CHÓT ({conds['days_to_deadline']} ngày còn lại)",
        f"[{'X' if conds['vni_dca_t1'] else ' '}] VN-Index <= 1,900 (DCA Tranche 1)",
        f"[{'X' if conds['vni_dca_t2'] else ' '}] VN-Index <= 1,860 (DCA Tranche 2)",
        f"[{'X' if conds['vni_dca_t3'] else ' '}] VN-Index <= 1,820 (DCA Tranche 3)",
        f"[{'X' if conds['mbb_at_target'] else ' '}] MBB <= 26,000 VND",
        f"[{'X' if conds['ree_at_target'] else ' '}] REE <= 62,000 VND",
        f"[{'X' if conds['e1v_at_target'] else ' '}] E1VFVN30 <= 36,000 VND",
        "",
        f"MỨC ĐỘ KHẨN CẤP: {conds['urgency']}",
        "",
        "Dựa trên dữ liệu trên, hãy cung cấp:",
        "1. Đánh giá tình hình thị trường hiện tại",
        "2. Khuyến nghị hành động cụ thể hôm nay (bán/giữ/mua thêm)",
        "3. Các rủi ro cần chú ý trong 24-48h tới",
        "4. Điều kiện nào cần đạt để chuyển sang bước tiếp theo",
    ]

    return "\n".join(lines)


def call_claude(user_message: str) -> tuple[str, dict]:
    """Call Claude with cached system prompt; return (text, usage_info)."""
    client = anthropic.Anthropic(
        http_client=httpx.Client(verify=False)
    )

    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=1500,
        system=[
            {
                "type": "text",
                "text": SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        messages=[{"role": "user", "content": user_message}],
    )

    text = response.content[0].text if response.content else "(Không có phản hồi)"
    usage = {
        "input_tokens":            response.usage.input_tokens,
        "output_tokens":           response.usage.output_tokens,
        "cache_read_input_tokens": getattr(response.usage, "cache_read_input_tokens", 0),
        "cache_creation_input_tokens": getattr(response.usage, "cache_creation_input_tokens", 0),
    }
    return text, usage


def print_report(data: dict, conds: dict, briefing: str, usage: dict) -> None:
    sep = "=" * 60
    thin = "-" * 60

    print(sep)
    print("   THEO DOI VANG HANG NGAY — CHIEN LUOC CHUYEN DOI CO PHIEU")
    print(f"   {datetime.now().strftime('%A, %d/%m/%Y %H:%M')}")
    print(sep)

    urgency = conds["urgency"]
    urgency_labels = {
        "KHAN_CAP_CAT_LO":    "!!! KHAN CAP: CAT LO !!!",
        "QUA_HAN_CHOT_BAN":   "!!! QUA HAN CHOT — BAN NGAY !!!",
        "DIEU_KIEN_BAN_DAT":  ">>> DIEU KIEN BAN DA DAT <<<",
        "TIEP_CAN_HAN_CHOT":  ">> TIEP CAN HAN CHOT 30/6 <<",
        "THEO_DOI_THUONG":    "   Theo doi thuong   ",
    }
    print(f"\n  [{urgency_labels.get(urgency, urgency)}]\n")

    print(thin)
    print("  GIA THI TRUONG")
    print(thin)
    xau = data.get("xau_usd")
    vnd = data.get("vnd_per_luong")
    vni = data.get("vn_index")
    print(f"  XAU/USD   : ${xau:>10,.2f}" if xau else "  XAU/USD   : N/A")
    print(f"  Vang 9999 : {format_vnd(vnd):>14}/luong" if vnd else "  Vang 9999 : N/A")
    print(f"  VN-Index  : {vni:>10,.2f}" if vni else "  VN-Index  : N/A")
    print(f"  MBB       : {data.get('mbb'):>10,.0f} VND" if data.get("mbb") else "  MBB       : N/A")
    print(f"  REE       : {data.get('ree'):>10,.0f} VND" if data.get("ree") else "  REE       : N/A")
    print(f"  E1VFVN30  : {data.get('e1vfvn30'):>10,.0f} VND" if data.get("e1vfvn30") else "  E1VFVN30  : N/A")

    print(thin)
    print("  KIEM TRA DIEU KIEN")
    print(thin)
    flags = [
        ("CAT LO (XAU<$4,200 / Vang<155M)",   conds["stop_loss_triggered"], True),
        ("XAU/USD >= $4,600",                   conds["sell_step2_xau"],     False),
        ("Vang >= 163M VND/luong",              conds["sell_step2_vnd"],     False),
        ("DIEU KIEN BAN BUOC 2 DAY DU",         conds["sell_step2_signal"],  False),
        (f"Han chot 30/6 ({conds['days_to_deadline']}d con lai)", conds["deadline_urgent"], True),
        ("VN-Index <= 1,900 (DCA T1)",          conds["vni_dca_t1"],         False),
        ("VN-Index <= 1,860 (DCA T2)",          conds["vni_dca_t2"],         False),
        ("VN-Index <= 1,820 (DCA T3)",          conds["vni_dca_t3"],         False),
        ("MBB <= 26,000 VND",                   conds["mbb_at_target"],      False),
        ("REE <= 62,000 VND",                   conds["ree_at_target"],      False),
        ("E1VFVN30 <= 36,000 VND",              conds["e1v_at_target"],      False),
    ]
    for label, active, is_warning in flags:
        marker = "[!]" if (active and is_warning) else "[v]" if active else "[ ]"
        print(f"  {marker} {label}")

    print(thin)
    print("  NHAN DINH TU CLAUDE AI")
    print(thin)
    for line in briefing.split("\n"):
        print(f"  {line}")

    print(thin)
    tokens_cached = usage.get("cache_read_input_tokens", 0)
    tokens_new    = usage.get("cache_creation_input_tokens", 0)
    cache_note = f"(cache hit: {tokens_cached} tokens)" if tokens_cached > 0 else f"(cache created: {tokens_new} tokens)"
    print(f"  API: {usage['input_tokens']} in / {usage['output_tokens']} out {cache_note}")
    print(sep)


def main():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("LOI: Chua dat bien moi truong ANTHROPIC_API_KEY.")
        print("     Chay: set ANTHROPIC_API_KEY=sk-ant-...")
        print("     hoac them vao System Environment Variables cua Windows.")
        sys.exit(1)

    print("Dang lay du lieu thi truong...")
    data = fetch_market_data()
    conds = evaluate_conditions(data)
    user_msg = build_user_message(data, conds)

    print("Dang goi Claude AI...")
    try:
        briefing, usage = call_claude(user_msg)
    except Exception as e:
        briefing = f"Loi khi goi Claude API: {e}"
        usage = {"input_tokens": 0, "output_tokens": 0,
                 "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}

    print_report(data, conds, briefing, usage)


if __name__ == "__main__":
    main()
