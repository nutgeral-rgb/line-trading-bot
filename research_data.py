"""Research data written by the Claude research assistant (data/research.json).

The bot's server cannot always fetch Thai fundamentals from Yahoo. A separate
research assistant collects them and commits ``data/research.json``; this
module reads that file and turns it into screening context.

Rules kept consistent with fundamental_analysis:
- research figures only *fill gaps*; they never override Yahoo/statement data;
- missing or stale data is never treated as a pass;
- output is a screening aid, not a buy/sell instruction.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
from datetime import date, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

RESEARCH_PATH = Path(os.environ.get(
    "RESEARCH_DATA_PATH", Path(__file__).with_name("data") / "research.json"))
MAX_AGE_DAYS = 60

# Banks/lenders: debt/equity is not a meaningful screen.
FINANCIALS = {
    "AEONTS.BK", "BAM.BK", "BBL.BK", "KBANK.BK", "KKP.BK", "KTB.BK",
    "KTC.BK", "MTC.BK", "SAWAD.BK", "SCB.BK", "TCAP.BK", "TIDLOR.BK",
    "TISCO.BK", "TTB.BK", "JMT.BK",
}

_NUMERIC_FIELDS = (
    "price", "market_cap_thb", "pe", "pb", "roe", "roa", "debt_to_equity",
    "current_ratio", "net_margin", "fcf_ttm_thb", "payout_ratio",
    "dividend_yield", "div_growth_1y", "years_div_growth",
    "eps_growth_3y_forecast", "forward_pe", "dividend_per_share",
)
# Thai listed companies must file quarterly results within 45 days of
# quarter end and annual results within 60 days (Q4).
_FILING_DAYS = {3: 45, 6: 45, 9: 45, 12: 60}
_FORWARD_PE_WARN_RATIO = 1.03  # PTT Nov-2026: 9.22 vs 8.81 (+4.7%)

_lock = threading.Lock()
_cache = {"mtime": None, "path": None, "data": None}


def _clean_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def load_research(path=None):
    """Return {"stocks": {...}, ...} or None when the file is missing/invalid.

    Re-reads the file only when its modification time changes.
    """
    path = Path(path or RESEARCH_PATH)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    with _lock:
        if _cache["path"] == str(path) and _cache["mtime"] == mtime:
            return _cache["data"]
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("schema_version") != 1 or not isinstance(raw.get("stocks"), dict):
                raise ValueError("unsupported research schema")
            stocks = {}
            for symbol, row in raw["stocks"].items():
                if not isinstance(row, dict):
                    continue
                clean = {key: _clean_number(row.get(key)) for key in _NUMERIC_FIELDS}
                try:
                    clean["as_of"] = date.fromisoformat(str(row.get("as_of")))
                except ValueError:
                    clean["as_of"] = None
                history = row.get("dividend_history")
                clean["dividend_history"] = (
                    {str(k): _clean_number(v) for k, v in history.items()}
                    if isinstance(history, dict) else {}
                )
                clean["source_url"] = row.get("source_url") or raw.get("default_source")
                basis = row.get("dividend_basis")
                clean["dividend_basis"] = str(basis)[:80] if basis else None
                stocks[symbol.upper()] = clean
            data = {"generated_at": raw.get("generated_at"),
                    "source": raw.get("default_source"), "stocks": stocks}
        except Exception as exc:
            logger.warning("อ่านไฟล์ข้อมูลวิจัยไม่สำเร็จ: %s", type(exc).__name__)
            data = None
        _cache.update(mtime=mtime, path=str(path), data=data)
        return data


def get_stock(symbol, path=None):
    data = load_research(path)
    if not data:
        return None
    return data["stocks"].get(symbol.upper())


def age_days(row, today=None):
    if not row or row.get("as_of") is None:
        return None
    return ((today or date.today()) - row["as_of"]).days


def is_fresh(row, today=None):
    age = age_days(row, today)
    return age is not None and 0 <= age <= MAX_AGE_DAYS


def latest_filed_quarter(today=None):
    """Most recent quarter end whose filing deadline has already passed."""
    today = today or date.today()
    year = today.year
    candidates = []
    for y in (year, year - 1):
        for month, days in _FILING_DAYS.items():
            end = date(y, month, 30 if month in (6, 9) else 31)
            if end + timedelta(days=days) <= today:
                candidates.append((end, end + timedelta(days=days)))
    return max(candidates) if candidates else (None, None)


def predates_latest_results(row, statement_end=None, today=None):
    """True when the research row was captured before the latest results
    were due, so its P/E, ROE and margins may still exclude that quarter.

    ``statement_end`` (the bot's newest statement date) is used when known;
    otherwise the latest quarter whose filing deadline has passed.
    """
    if not row or row.get("as_of") is None:
        return False
    today = today or date.today()
    if statement_end is not None:
        deadline = statement_end + timedelta(days=_FILING_DAYS.get(statement_end.month, 45))
        if deadline > today:
            return False
    else:
        _, deadline = latest_filed_quarter(today)
        if deadline is None:
            return False
    return row["as_of"] < deadline


def earnings_expected_to_fall(row):
    pe, fwd = row.get("pe"), row.get("forward_pe")
    return pe is not None and fwd is not None and pe > 0 and fwd > pe * _FORWARD_PE_WARN_RATIO


def quality_flags(symbol, row, today=None):
    """Warnings derived from the numbers themselves (no hidden judgement)."""
    flags = []
    payout = row.get("payout_ratio")
    if payout is not None and payout > 1.0:
        flags.append(f"payout {payout * 100:.0f}% จ่ายเกินกำไร อาจไม่ยั่งยืน")
    growth = row.get("div_growth_1y")
    if growth is not None and growth > 1.0:
        flags.append("ปันผลปีล่าสุดโตเกิน 100% อาจรวมปันผลพิเศษ")
    if growth is not None and growth < 0:
        flags.append(f"ปันผลลดลง {abs(growth) * 100:.0f}% ในปีล่าสุด")
    de = row.get("debt_to_equity")
    if symbol not in FINANCIALS and de is not None and de > 2.0:
        flags.append(f"หนี้/ทุน {de:.1f} เท่า สูง")
    roe, roa = row.get("roe"), row.get("roa")
    if roe is not None and roa is not None and roe > 0 > roa:
        flags.append("ROE กับ ROA ขัดกัน ต้องตรวจกับงบจริง")
    if row.get("fcf_ttm_thb") is not None and row["fcf_ttm_thb"] < 0:
        flags.append("FCF ติดลบ")
    if earnings_expected_to_fall(row):
        flags.append(f"Forward P/E {row['forward_pe']:.1f} > P/E {row['pe']:.1f} ตลาดคาดกำไรปีหน้าลดลง")
    if predates_latest_results(row, today=today):
        flags.append("ข้อมูลอาจยังไม่รวมงบไตรมาสล่าสุด")
    if not is_fresh(row, today):
        age = age_days(row, today)
        flags.append("ข้อมูลเก่า" + (f" {age} วัน" if age is not None else " ไม่ทราบวันที่"))
    return flags


def dividend_score(symbol, row):
    """(passed, available) over 5 checks; missing data counts as not available."""
    checks = []
    y = row.get("dividend_yield")
    checks.append(None if y is None else y >= 0.04)
    p = row.get("payout_ratio")
    checks.append(None if p is None else 0 < p <= 0.85)
    if symbol in FINANCIALS:
        checks.append(None)
    else:
        de = row.get("debt_to_equity")
        checks.append(None if de is None else de <= 1.5)
    roe = row.get("roe")
    checks.append(None if roe is None else roe >= 0.10)
    fcf = row.get("fcf_ttm_thb")
    checks.append(None if fcf is None else fcf > 0)
    known = [c for c in checks if c is not None]
    return sum(known), len(known)


def growth_score(symbol, row):
    checks = []
    g = row.get("eps_growth_3y_forecast")
    if earnings_expected_to_fall(row):
        # A high multi-year growth forecast measured from a depressed base
        # does not count when next year's earnings are expected to drop.
        checks.append(False)
    else:
        checks.append(None if g is None else g >= 0.08)
    roe = row.get("roe")
    checks.append(None if roe is None else roe >= 0.15)
    m = row.get("net_margin")
    checks.append(None if m is None else m >= 0.10)
    pe = row.get("pe")
    checks.append(None if pe is None else 0 < pe <= 25)
    if symbol in FINANCIALS:
        checks.append(None)
    else:
        de = row.get("debt_to_equity")
        checks.append(None if de is None else de <= 1.0)
    known = [c for c in checks if c is not None]
    return sum(known), len(known)


def _pct(value):
    return "-" if value is None else f"{value * 100:.1f}%"


def _num(value, fmt="{:.2f}"):
    return "-" if value is None else fmt.format(value)


def stock_report(symbol, path=None, today=None):
    symbol = symbol.upper()
    if not symbol.endswith(".BK"):
        symbol += ".BK"
    row = get_stock(symbol, path)
    if row is None:
        return (f"ยังไม่มีข้อมูลวิจัยของ {symbol.replace('.BK', '')} "
                "ขอให้ผู้ช่วยวิจัยเพิ่มหุ้นนี้ในไฟล์ data/research.json")
    d_pass, d_avail = dividend_score(symbol, row)
    g_pass, g_avail = growth_score(symbol, row)
    lines = [
        f"🔎 ข้อมูลวิจัย {symbol.replace('.BK', '')} (ณ {row['as_of'] or 'ไม่ทราบ'})",
        f"ราคา {_num(row['price'])} | P/E {_num(row['pe'], '{:.1f}')} | P/B {_num(row['pb'])}",
        f"ปันผล {_pct(row['dividend_yield'])} | payout {_pct(row['payout_ratio'])}"
        f" | ปันผลโต 1 ปี {_pct(row['div_growth_1y'])}",
        f"ROE {_pct(row['roe'])} | ROA {_pct(row['roa'])} | อัตรากำไรสุทธิ {_pct(row['net_margin'])}",
        ("หนี้/ทุน: ไม่ใช้กับธุรกิจการเงิน" if symbol in FINANCIALS
         else f"หนี้/ทุน {_num(row['debt_to_equity'])} เท่า"),
        f"คาดการณ์ EPS โต 3 ปี {_pct(row['eps_growth_3y_forecast'])}"
        f" | Forward P/E {_num(row['forward_pe'], '{:.1f}')}",
        f"คะแนนปันผล {d_pass}/{d_avail} | คะแนนเติบโต {g_pass}/{g_avail}",
    ]
    history = {k: v for k, v in row["dividend_history"].items() if v is not None}
    if history:
        lines.append("ปันผล/หุ้นรายปี: " + ", ".join(f"{k}: {v:g}" for k, v in sorted(history.items())))
    flags = quality_flags(symbol, row, today)
    lines.append("⚠️ " + "; ".join(flags) if flags else "ไม่พบธงเตือนจากตัวเลขที่มี")
    lines.append(f"แหล่ง: {row['source_url']}")
    lines.append("ใช้คัดกรองเบื้องต้น ไม่ใช่คำแนะนำซื้อขาย ตรวจงบ/ประกาศ SET ก่อนตัดสินใจ")
    return "\n".join(lines)


def screen_report(path=None, today=None, limit=5):
    data = load_research(path)
    if not data or not data["stocks"]:
        return "ยังไม่มีไฟล์ข้อมูลวิจัย (data/research.json) หรืออ่านไม่ได้"
    ranked_div, ranked_growth = [], []
    for symbol, row in data["stocks"].items():
        flags = quality_flags(symbol, row, today)
        d_pass, d_avail = dividend_score(symbol, row)
        g_pass, g_avail = growth_score(symbol, row)
        penalty = len(flags)
        ranked_div.append((d_pass - 0.5 * penalty, row.get("dividend_yield") or 0,
                           symbol, d_pass, d_avail, row, flags))
        ranked_growth.append((g_pass - 0.5 * penalty, row.get("eps_growth_3y_forecast") or 0,
                              symbol, g_pass, g_avail, row, flags))
    ranked_div.sort(key=lambda r: (r[0], r[1]), reverse=True)
    ranked_growth.sort(key=lambda r: (r[0], r[1]), reverse=True)

    lines = [f"📚 คัดหุ้นจากข้อมูลวิจัย (ไฟล์ {data.get('generated_at') or '-'})",
             "", "💰 ปันผลสม่ำเสมอ+โครงสร้างดี"]
    for _, _, symbol, passed, avail, row, flags in ranked_div[:limit]:
        lines.append(f"• {symbol.replace('.BK', '')} {passed}/{avail} ปันผล {_pct(row['dividend_yield'])}"
                     f" payout {_pct(row['payout_ratio'])}" + (f" ⚠️{len(flags)}" if flags else ""))
    lines += ["", "📈 เติบโต"]
    for _, _, symbol, passed, avail, row, flags in ranked_growth[:limit]:
        lines.append(f"• {symbol.replace('.BK', '')} {passed}/{avail} EPS 3ปี {_pct(row['eps_growth_3y_forecast'])}"
                     f" ROE {_pct(row['roe'])}" + (f" ⚠️{len(flags)}" if flags else ""))
    lines += ["", "⚠️ = จำนวนธงเตือน ดูรายละเอียด: ข้อมูลวิจัย PTT",
              "ใช้คัดกรองเบื้องต้น ไม่ใช่คำแนะนำซื้อขาย"]
    return "\n".join(lines)


def dividend_per_share(row):
    """Explicit DPS if recorded, else implied from yield x price on as_of."""
    if row.get("dividend_per_share") is not None:
        return row["dividend_per_share"], row.get("dividend_basis") or "ตามแหล่งข้อมูล"
    if row.get("dividend_yield") is not None and row.get("price"):
        return row["dividend_yield"] * row["price"], "คำนวณจากผลตอบแทนปันผล x ราคา ณ วันข้อมูล"
    return None, None


def dividend_line(symbol, close=None, statement_end=None, path=None, today=None):
    """One-line dividend context for the analyse command, priced at the
    bot's own latest close. Returns None when there is no research row."""
    row = get_stock(symbol, path)
    if row is None:
        return None
    dps, basis = dividend_per_share(row)
    as_of = row["as_of"] or "ไม่ทราบ"
    if dps is None or dps <= 0:
        text = f"💰 ปันผล: ไม่มีข้อมูลในไฟล์วิจัย (ณ {as_of})"
    elif close and close > 0:
        text = (f"💰 ปันผล {dps:.2f} บาท/หุ้น ≈ {dps / close * 100:.1f}% ที่ราคา {close:.2f}"
                f" (ข้อมูลวิจัย ณ {as_of}; {basis})")
    else:
        yield_text = _pct(row.get("dividend_yield"))
        text = f"💰 ปันผล {dps:.2f} บาท/หุ้น ≈ {yield_text} (ข้อมูลวิจัย ณ {as_of}; {basis})"
    if row.get("payout_ratio") is not None:
        text += f" | payout {_pct(row['payout_ratio'])}"
    notes = []
    if row.get("payout_ratio") is not None and row["payout_ratio"] > 1.0:
        notes.append("จ่ายเกินกำไร")
    if earnings_expected_to_fall(row):
        notes.append("ตลาดคาดกำไรปีหน้าลดลง ปันผลอาจลดตาม")
    if predates_latest_results(row, statement_end, today):
        notes.append("ข้อมูลวิจัยเก็บก่อนงบไตรมาสล่าสุด")
    if not is_fresh(row, today):
        notes.append("ข้อมูลวิจัยเก่า")
    if notes:
        text += "\n⚠️ " + "; ".join(notes)
    return text


def fill_valuation_gaps(symbol, valuation, path=None, today=None):
    """Fill None valuation fields from fresh research data. Returns filled keys."""
    row = get_stock(symbol, path)
    if row is None or not is_fresh(row, today) or predates_latest_results(row, today=today):
        return []
    mapping = {"trailing_pe": "pe", "price_to_book": "pb",
               "return_on_equity": "roe", "return_on_assets": "roa",
               "net_margin_ttm": "net_margin"}
    filled = []
    for key, field in mapping.items():
        if valuation.get(key) is None and row.get(field) is not None:
            valuation[key] = row[field]
            filled.append(key)
    return filled


def research_command(text, path=None, today=None):
    """LINE commands: 'ข้อมูลวิจัย' / 'ข้อมูลวิจัย PTT'. None if not ours."""
    if text == "ข้อมูลวิจัย":
        return screen_report(path, today)
    if text.startswith("ข้อมูลวิจัย "):
        symbol = text[len("ข้อมูลวิจัย "):].strip().upper()
        if not symbol or not all(c.isalnum() or c in "-." for c in symbol) or len(symbol) > 15:
            return "รูปแบบชื่อหุ้นไม่ถูกต้อง ลองพิมพ์: ข้อมูลวิจัย PTT"
        return stock_report(symbol, path, today)
    return None
