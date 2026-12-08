"""Quarterly fundamentals and valuation context for SET candidates.

This is a screening aid, not a valuation model or buy/sell instruction.
Yahoo Finance data can be missing, stale, or inconsistent; unavailable data
must never be treated as a positive result. Auditor opinions are not exposed
by the quote source and are deliberately reported as unavailable.
"""
from __future__ import annotations

from collections import OrderedDict
from functools import lru_cache, wraps
from datetime import date, datetime
import logging
import math
import re
import time
import threading
from copy import deepcopy
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)


def _last_close(symbol):
    """Latest daily close from Yahoo's chart endpoint, or None.

    This endpoint keeps working when yfinance's quote pages are rate-limited,
    so valuation ratios can still be derived from statements plus price.
    """
    try:
        import requests

        response = requests.get(
            "https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{symbol}?range=5d&interval=1d",
            headers={"User-Agent": "Mozilla/5.0"}, timeout=10,
        )
        response.raise_for_status()
        closes = response.json()["chart"]["result"][0]["indicators"]["quote"][0]["close"]
        values = [float(c) for c in closes if c is not None]
        return values[-1] if values and math.isfinite(values[-1]) and values[-1] > 0 else None
    except Exception as exc:
        logger.info("ดึงราคาล่าสุดเพื่อคำนวณมูลค่าไม่สำเร็จ: symbol=%s error_type=%s",
                    symbol, type(exc).__name__)
        return None


def derive_valuation(price, shares_out, ttm_profit, equity, total_assets):
    """P/E, P/B, ROE, ROA from statements and price; each None if unusable.

    Approximations: ROE/ROA use period-end equity/assets, and P/E uses the
    latest share count, so they can differ from vendor figures when share
    counts or one-off items changed.
    """
    def ok(value):
        return value is not None and math.isfinite(value)

    result = {"trailing_pe": None, "price_to_book": None,
              "return_on_equity": None, "return_on_assets": None}
    if ok(price) and price > 0 and ok(shares_out) and shares_out > 0:
        cap = price * shares_out
        if ok(ttm_profit) and ttm_profit > 0:
            pe = cap / ttm_profit
            result["trailing_pe"] = pe if pe < 1000 else None
        if ok(equity) and equity > 0:
            result["price_to_book"] = cap / equity
    if ok(ttm_profit) and ok(equity) and equity > 0:
        result["return_on_equity"] = ttm_profit / equity
    if ok(ttm_profit) and ok(total_assets) and total_assets > 0:
        result["return_on_assets"] = ttm_profit / total_assets
    return result

# Debt/equity is not a useful comparable screen for banks and lenders.
_FINANCIALS = {
    "AEONTS.BK", "BAM.BK", "BBL.BK", "KBANK.BK", "KKP.BK", "KTB.BK",
    "KTC.BK", "MTC.BK", "SAWAD.BK", "SCB.BK", "TCAP.BK", "TIDLOR.BK",
    "TISCO.BK", "TTB.BK", "JMT.BK",
}
_MAX_STATEMENT_AGE_DAYS = 180
_QOQ_PROFIT_DROP_WARN = 0.20  # warn when latest-quarter profit falls >=20% QoQ
_MAX_STATEMENT_DATE_SPREAD_DAYS = 100
# Bound lock storage while coalescing concurrent requests for the same symbol.
_ANALYSIS_LOCKS = tuple(threading.Lock() for _ in range(32))


def _normalise(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _latest_values(frame, aliases, count):
    if frame is None or getattr(frame, "empty", True):
        return []
    wanted = {_normalise(alias) for alias in aliases}
    for label in frame.index:
        if _normalise(label) not in wanted:
            continue
        values = frame.loc[label]
        try:
            keys = sorted(values.index, key=lambda item: str(item), reverse=True)
            result = []
            for key in keys[:count]:
                value = float(values.loc[key])
                if not math.isfinite(value):
                    return []
                result.append(value)
            return result
        except (TypeError, ValueError, OverflowError):
            return []
    return []


def _column_dates(frame):
    if frame is None or getattr(frame, "empty", True):
        return []
    dates = []
    for value in frame.columns:
        try:
            if isinstance(value, datetime):
                parsed = value.date()
            elif isinstance(value, date):
                parsed = value
            else:
                parsed = date.fromisoformat(str(value)[:10])
            dates.append(parsed)
        except (TypeError, ValueError, OverflowError):
            continue
    return dates


def _number(info, *keys):
    for key in keys:
        try:
            value = float(info.get(key))
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(value) and value > 0:
            return value
    return None


def _finite_info_value(info, *keys):
    for key in keys:
        try:
            value = float(info.get(key))
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(value):
            return value
    return None


def analyze_fundamentals(symbol):
    """Refresh fundamentals/valuation context once per Bangkok calendar day."""
    day = datetime.now(ZoneInfo("Asia/Bangkok")).date().isoformat()
    symbol = symbol.strip().upper()
    with _ANALYSIS_LOCKS[hash(symbol) % len(_ANALYSIS_LOCKS)]:
        # Recheck the daily cache after acquiring the lock. Callers receive
        # independent objects so display/planning changes cannot poison it.
        return deepcopy(_analyze_fundamentals_for_day(symbol, day))


_INCOMPLETE_CACHE_SECONDS = 600
_DAILY_CACHE_MAX = 200


def _cached_for_day(func):
    """Cache per (symbol, day) like lru_cache, except results whose Yahoo
    statements came back empty (usually a rate limit) expire after
    _INCOMPLETE_CACHE_SECONDS so a later request can fetch them again
    instead of serving the partial answer for the rest of the day."""
    cache = OrderedDict()
    lock = threading.Lock()

    @wraps(func)
    def wrapper(symbol, day):
        key = (symbol, day)
        now = time.monotonic()
        with lock:
            hit = cache.get(key)
            if hit is not None and (hit[1] is None or hit[1] > now):
                cache.move_to_end(key)
                return hit[0]
        result = func(symbol, day)
        expires = (now + _INCOMPLETE_CACHE_SECONDS
                   if result.get("fetch_incomplete") else None)
        with lock:
            cache[key] = (result, expires)
            cache.move_to_end(key)
            while len(cache) > _DAILY_CACHE_MAX:
                cache.popitem(last=False)
        return result

    wrapper.cache_clear = lambda: cache.clear()
    return wrapper


def _frame_missing(frame):
    return frame is None or getattr(frame, "empty", True)


@_cached_for_day
def _analyze_fundamentals_for_day(symbol, day):
    """Return explicit pass/fail/unavailable evidence and valuation context."""
    is_financial = symbol in _FINANCIALS
    required = 4 if is_financial else 5
    empty_result = {
        "score": None, "available": 0, "required": required,
        "checks": {}, "sector": None, "valuation": {},
        "valuation_concern": None, "quality_warnings": [],
        "quality_penalty": 0, "statement_period": None,
        "statement_age_days": None, "source": "Yahoo Finance",
        "audit_opinion": None, "audit_opinion_available": False,
        "summary": "ดึงข้อมูลงบไม่ได้",
        "fetch_incomplete": True,
    }
    try:
        import yfinance as yf

        ticker = yf.Ticker(symbol)
        income = cashflow = balance = None
        for attempt in range(3):
            try:
                income = ticker.quarterly_income_stmt
                cashflow = ticker.quarterly_cashflow
                balance = ticker.quarterly_balance_sheet
                missing = [name for name, frame in (
                    ("income", income), ("cashflow", cashflow), ("balance", balance))
                    if _frame_missing(frame)]
                if missing and attempt < 2:
                    # yfinance often returns an empty frame instead of
                    # raising when Yahoo rate-limits; retry on a new ticker.
                    delay = 2 ** (attempt + 1)
                    logger.info(
                        "ข้อมูลงบว่าง (อาจโดนจำกัดคำขอ): symbol=%s missing=%s retry=%d delay=%ds",
                        symbol, ",".join(missing), attempt + 1, delay,
                    )
                    time.sleep(delay)
                    ticker = yf.Ticker(symbol)
                    continue
                break
            except Exception as exc:
                is_rate_limited = (
                    "ratelimit" in type(exc).__name__.lower()
                    or "too many requests" in str(exc).lower()
                    or "rate limited" in str(exc).lower()
                )
                if not is_rate_limited or attempt == 2:
                    logger.warning(
                        "ดึงข้อมูลงบไม่สำเร็จ: symbol=%s error_type=%s",
                        symbol, type(exc).__name__,
                    )
                    income = cashflow = balance = None
                    break
                delay = 2 ** (attempt + 1)
                logger.info(
                    "Yahoo Finance จำกัดคำขอข้อมูลงบ: symbol=%s retry=%d delay=%ds",
                    symbol, attempt + 1, delay,
                )
                time.sleep(delay)
        try:
            info = ticker.info or {}
        except Exception as exc:
            logger.info(
                "ดึง valuation metadata ไม่สำเร็จ: symbol=%s error_type=%s",
                symbol, type(exc).__name__,
            )
            info = {}
    except Exception as exc:
        logger.warning(
            "เตรียมดึงข้อมูลงบไม่สำเร็จ: symbol=%s error_type=%s",
            symbol, type(exc).__name__,
        )
        return empty_result

    fetch_incomplete = any(_frame_missing(f) for f in (income, cashflow, balance))
    checks = {}
    details = []
    quality_warnings = []
    if fetch_incomplete:
        details.append("งบจาก Yahoo มาไม่ครบ (อาจโดนจำกัดคำขอ) ลองใหม่อีกประมาณ 10 นาที")

    period_by_statement = {
        "income": max(_column_dates(income), default=None),
        "cashflow": max(_column_dates(cashflow), default=None),
        "balance": max(_column_dates(balance), default=None),
    }
    statement_dates = [value for value in period_by_statement.values() if value]
    statement_period = min(statement_dates).isoformat() if statement_dates else None
    statement_age_days = None
    if len(statement_dates) == 3:
        oldest, newest = min(statement_dates), max(statement_dates)
        try:
            reference_day = date.fromisoformat(day)
            statement_age_days = (reference_day - oldest).days
            dates_aligned = (newest - oldest).days <= _MAX_STATEMENT_DATE_SPREAD_DAYS
            fresh = (
                0 <= statement_age_days <= _MAX_STATEMENT_AGE_DAYS
                and newest <= reference_day
                and dates_aligned
            )
            checks["financial_freshness"] = fresh
            details.append(
                f"งบถึง {oldest.isoformat()} อายุ {statement_age_days} วัน"
            )
            if not dates_aligned:
                quality_warnings.append("งบแต่ละชุดอาจเป็นคนละงวด")
            if statement_age_days > _MAX_STATEMENT_AGE_DAYS:
                quality_warnings.append("งบเก่ากว่า 180 วัน")
            elif newest > reference_day:
                quality_warnings.append("วันที่งบใหม่กว่าวันปัจจุบัน")
        except (TypeError, ValueError):
            details.append("วันงบ: อ่านวันที่ไม่ได้")
    else:
        details.append("วันงบ: ข้อมูลวันสิ้นงวดไม่ครบ")
    if "financial_freshness" not in checks:
        quality_warnings.append("ตรวจความใหม่ของงบไม่ได้")

    revenue = _latest_values(income, ("Total Revenue", "Operating Revenue"), 5)
    if len(revenue) >= 5 and revenue[4] != 0:
        growth = revenue[0] / revenue[4] - 1
        if math.isfinite(growth):
            checks["revenue_growth"] = growth > 0
            details.append(f"รายได้ YoY {growth * 100:+.1f}%")
    else:
        details.append("รายได้ YoY: ไม่มีข้อมูล")

    profits = _latest_values(
        income,
        ("Net Income", "Net Income Common Stockholders", "Net Income From Continuing Operations"),
        5,
    )
    if len(profits) >= 4:
        profitable = sum(value > 0 for value in profits[:4])
        ttm_profit = sum(profits[:4])
        checks["earnings"] = ttm_profit > 0 and profitable >= 3
        details.append(f"กำไรบวก {profitable}/4 ไตรมาส")
        # Latest quarter vs the one before: catches peak/cyclical earnings
        # that a "profitable 4/4" count alone would miss.
        latest, previous = profits[0], profits[1]
        if previous > 0:
            change = latest / previous - 1
            details.append(f"กำไรไตรมาสล่าสุด QoQ {change * 100:+.1f}%")
            if latest <= 0:
                quality_warnings.append("ไตรมาสล่าสุดพลิกเป็นขาดทุน")
            elif change <= -_QOQ_PROFIT_DROP_WARN:
                quality_warnings.append(
                    f"กำไรไตรมาสล่าสุดลด {abs(change) * 100:.0f}% จากไตรมาสก่อน"
                )
    else:
        ttm_profit = None
        details.append("กำไร: งบไม่ครบ 4 ไตรมาส")

    operating_cash = _latest_values(
        cashflow,
        ("Operating Cash Flow", "Cash Flow From Continuing Operating Activities"),
        4,
    )
    if len(operating_cash) >= 4:
        ttm_operating_cash = sum(operating_cash[:4])
        cashflow_positive = ttm_operating_cash > 0
        checks["operating_cashflow"] = cashflow_positive
        details.append("กระแสเงินสดดำเนินงาน " + ("บวก" if cashflow_positive else "ลบ"))
    else:
        ttm_operating_cash = None
        details.append("กระแสเงินสด: ข้อมูลไม่ครบ")

    if is_financial:
        details.append("ไม่ใช้หนี้/ทุนกับธุรกิจการเงิน")
    else:
        debt = _latest_values(balance, ("Total Debt",), 1)
        equity = _latest_values(
            balance,
            ("Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest"),
            1,
        )
        if debt and equity and equity[0] > 0:
            ratio = debt[0] / equity[0]
            checks["leverage"] = math.isfinite(ratio) and ratio <= 2.0
            details.append(f"หนี้/ทุน {ratio:.1f} เท่า")
        else:
            details.append("หนี้/ทุน: ข้อมูลไม่ครบ")

    # Supplemental quality measures are warnings/ranking evidence, not hidden
    # hard gates: sector-specific capital needs make universal cutoffs unsafe.
    ttm_revenue = sum(revenue[:4]) if len(revenue) >= 4 else None
    net_margin = (
        ttm_profit / ttm_revenue
        if ttm_profit is not None and ttm_revenue and ttm_revenue > 0
        else None
    )
    if net_margin is not None:
        details.append(f"อัตรากำไรสุทธิ {net_margin * 100:.1f}%")
        if net_margin <= 0:
            quality_warnings.append("อัตรากำไรสุทธิไม่เป็นบวก")

    capex = _latest_values(
        cashflow,
        ("Capital Expenditure", "Capital Expenditures", "Purchase Of PPE"),
        4,
    )
    free_cash_flow = None
    if ttm_operating_cash is not None and len(capex) >= 4:
        free_cash_flow = ttm_operating_cash - sum(abs(value) for value in capex[:4])
        details.append(
            "FCF 4 ไตรมาส " + ("บวก" if free_cash_flow >= 0 else "ลบ")
        )
        if free_cash_flow < 0:
            quality_warnings.append("กระแสเงินสดอิสระ 4 ไตรมาสติดลบ")
    else:
        details.append("FCF: ข้อมูลไม่ครบ")

    ebit = _latest_values(income, ("EBIT", "Operating Income"), 4)
    interest = _latest_values(
        income,
        (
            "Interest Expense Non Operating",
            "Interest Expense Non Operating Net Non Operating Interest Income Expense",
            "Interest Expense",
        ),
        4,
    )
    interest_coverage = None
    if len(ebit) >= 4 and len(interest) >= 4:
        interest_total = sum(abs(value) for value in interest[:4])
        if interest_total > 0:
            interest_coverage = sum(ebit[:4]) / interest_total
            details.append(f"ความสามารถจ่ายดอกเบี้ย {interest_coverage:.1f} เท่า")
            if interest_coverage < 2:
                quality_warnings.append("ความสามารถจ่ายดอกเบี้ยต่ำกว่า 2 เท่า")

    shares = _latest_values(
        income,
        ("Diluted Average Shares", "Basic Average Shares", "Ordinary Shares Number"),
        5,
    )
    share_change = None
    if len(shares) >= 5 and shares[4] > 0:
        share_change = shares[0] / shares[4] - 1
        details.append(f"จำนวนหุ้นเฉลี่ย YoY {share_change * 100:+.1f}%")
        if share_change > 0.05:
            quality_warnings.append("จำนวนหุ้นเฉลี่ยเพิ่มเกิน 5% YoY")

    try:
        sector = info.get("sector") or info.get("industry")
    except Exception:
        sector = None
    pe = _number(info, "trailingPE")
    pb = _number(info, "priceToBook")
    roe = _finite_info_value(info, "returnOnEquity")
    roa = _finite_info_value(info, "returnOnAssets")
    valuation_source = "Yahoo" if (pe is not None or pb is not None) else None
    if pe is None or pb is None or roe is None or roa is None:
        equity_now = _latest_values(
            balance,
            ("Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest"), 1)
        assets_now = _latest_values(balance, ("Total Assets",), 1)
        shares_out = _latest_values(balance, ("Ordinary Shares Number", "Share Issued"), 1)
        derived = derive_valuation(
            _last_close(symbol) if shares_out else None,
            shares_out[0] if shares_out else None, ttm_profit,
            equity_now[0] if equity_now else None,
            assets_now[0] if assets_now else None)
        used = [k for k, v in derived.items() if v is not None and {
            "trailing_pe": pe, "price_to_book": pb,
            "return_on_equity": roe, "return_on_assets": roa}[k] is None]
        pe = pe if pe is not None else derived["trailing_pe"]
        pb = pb if pb is not None else derived["price_to_book"]
        roe = roe if roe is not None else derived["return_on_equity"]
        roa = roa if roa is not None else derived["return_on_assets"]
        if used:
            valuation_source = "คำนวณจากงบและราคา" if valuation_source is None else "Yahoo+คำนวณ"
    valuation = {
        "source": valuation_source,
        "trailing_pe": pe,
        "price_to_book": pb,
        "return_on_equity": roe,
        "return_on_assets": roa,
        "net_margin_ttm": net_margin,
        "free_cash_flow_ttm": free_cash_flow,
        "interest_coverage_ttm": interest_coverage,
        "diluted_shares_yoy_change": share_change,
    }
    # Fill remaining gaps from the research assistant's file (never overrides).
    try:
        import research_data

        filled = research_data.fill_valuation_gaps(symbol, valuation)
    except Exception as exc:
        logger.info("ใช้ข้อมูลวิจัยเติมช่องว่างไม่สำเร็จ: %s", type(exc).__name__)
        filled = []
    if filled:
        pe, pb = valuation["trailing_pe"], valuation["price_to_book"]
        roe, roa = valuation["return_on_equity"], valuation["return_on_assets"]
        valuation["source"] = ((valuation["source"] + "+") if valuation["source"] else "") + "ข้อมูลวิจัย"
        details.append("เติมจากข้อมูลวิจัย: " + ", ".join(filled))
    if roe is not None:
        details.append(f"ROE {roe * 100:.1f}%")
        if roe < 0:
            quality_warnings.append("ROE ติดลบ")
    if roa is not None:
        details.append(f"ROA {roa * 100:.1f}%")
        if roa < 0:
            quality_warnings.append("ROA ติดลบ")

    # Absolute valuation limits are review flags only. Sector medians are
    # compared by the portfolio planner where enough peers are available.
    elevated = []
    if pe is not None and pe > 35:
        elevated.append("P/E สูงกว่า 35")
    pb_limit = 2.5 if is_financial else 5.0
    if pb is not None and pb > pb_limit:
        elevated.append(f"P/B สูงกว่า {pb_limit:g}")
    valuation_concern = len(elevated)
    if pe is None and pb is None:
        details.append("P/E/P/B: ไม่มีข้อมูล")
    else:
        details.append(
            ("P/E " + (f"{pe:.1f}" if pe is not None else "ไม่มีข้อมูล"))
            + ", "
            + ("P/B " + (f"{pb:.2f}" if pb is not None else "ไม่มีข้อมูล"))
            + (" (คำนวณจากงบและราคา)" if valuation_source == "คำนวณจากงบและราคา" else "")
        )
    if elevated:
        details.append("ควรทบทวนมูลค่า: " + ", ".join(elevated))

    if quality_warnings:
        details.append("ธงคุณภาพ: " + ", ".join(dict.fromkeys(quality_warnings[:3])))
    else:
        details.append("คุณภาพกำไรเบื้องต้น: ไม่พบธงเตือนจากข้อมูลที่มี")
    details.append("ความเห็นผู้สอบบัญชี: แหล่งข้อมูลนี้ไม่มีข้อมูล ต้องตรวจ SET/ก.ล.ต.")

    score = sum(bool(value) for value in checks.values())
    available = len(checks)
    if available < required:
        label = f"ข้อมูลพื้นฐานไม่ครบ ({available}/{required})"
    elif score == required:
        label = "ผ่านเกณฑ์พื้นฐานครบ"
    else:
        label = f"พื้นฐานผ่าน {score}/{required}"
    summary = label + (" | " + "; ".join(details) if details else "")
    return {
        "score": score if available else None,
        "available": available,
        "required": required,
        "checks": checks,
        "sector": sector,
        "valuation": valuation,
        "valuation_concern": valuation_concern if pe is not None or pb is not None else None,
        "quality_warnings": list(dict.fromkeys(quality_warnings)),
        "quality_penalty": len(set(quality_warnings)),
        "statement_period": statement_period,
        "statement_age_days": statement_age_days,
        "source": "Yahoo Finance",
        "audit_opinion": None,
        "audit_opinion_available": False,
        "summary": summary,
        "fetch_incomplete": fetch_incomplete,
    }
