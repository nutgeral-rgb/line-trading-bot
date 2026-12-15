"""Checks for the accuracy improvements found when comparing PTT data:
QoQ profit-drop warning, dividend priced at the bot's close, and research
rows captured before the latest results or with falling forward earnings."""
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import fundamental_analysis as fa
import research_data as rd

QUARTERS = pd.to_datetime(['2026-09-30', '2026-06-30', '2026-03-31',
                           '2025-12-31', '2025-09-30'])


def ticker_with_profits(profits):
    class Ticker:
        quarterly_income_stmt = pd.DataFrame(
            [profits, [1000] * 5], index=['Net Income', 'Total Revenue'], columns=QUARTERS)
        quarterly_cashflow = pd.DataFrame(
            [[100] * 5, [-10] * 5], index=['Operating Cash Flow', 'Capital Expenditure'],
            columns=QUARTERS)
        quarterly_balance_sheet = pd.DataFrame(
            [[2000] * 5, [5000] * 5, [100] * 5, [500] * 5],
            index=['Stockholders Equity', 'Total Assets', 'Ordinary Shares Number', 'Total Debt'],
            columns=QUARTERS)
        info = {}
    return Ticker()


def analyse(profits, day):
    with patch('yfinance.Ticker', return_value=ticker_with_profits(profits)), \
            patch.object(fa, '_last_close', return_value=50.0):
        return fa._analyze_fundamentals_for_day.__wrapped__('TEST.BK', day)


class QoQProfitWarningTests(unittest.TestCase):
    def test_drop_over_threshold_is_flagged(self):
        result = analyse([40, 52, 30, 30, 20], '2026-11-20')
        self.assertTrue(any('ลด 23%' in w for w in result['quality_warnings']))
        self.assertIn('QoQ -23.1%', result['summary'])

    def test_small_drop_is_reported_but_not_flagged(self):
        result = analyse([48, 52, 30, 30, 20], '2026-11-21')
        self.assertFalse(any('ไตรมาสก่อน' in w for w in result['quality_warnings']))
        self.assertIn('QoQ -7.7%', result['summary'])

    def test_swing_to_loss_is_flagged(self):
        result = analyse([-5, 52, 30, 30, 20], '2026-11-22')
        self.assertIn('ไตรมาสล่าสุดพลิกเป็นขาดทุน', result['quality_warnings'])


ROW = {"as_of": "2026-11-20", "price": 40.0, "pe": 8.8, "forward_pe": 9.2,
       "dividend_yield": 0.065, "payout_ratio": 0.7, "roe": 0.12,
       "eps_growth_3y_forecast": 0.17, "net_margin": 0.05, "debt_to_equity": 0.6}


def write(tmp, stocks):
    path = Path(tmp) / 'research.json'
    path.write_text(json.dumps({"schema_version": 1, "stocks": stocks}), encoding='utf-8')
    return path


class ResearchAccuracyTests(unittest.TestCase):
    def test_dividend_priced_at_bot_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write(tmp, {"X.BK": dict(ROW, dividend_per_share=2.6, dividend_basis="TTM")})
            text = rd.dividend_line("X.BK", 38.2, path=path, today=date(2026, 12, 8))
            self.assertIn("2.60 บาท/หุ้น ≈ 6.8% ที่ราคา 38.20", text)
            self.assertIn("TTM", text)

    def test_dividend_implied_from_yield_when_no_dps(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write(tmp, {"X.BK": ROW})
            text = rd.dividend_line("X.BK", 40.0, path=path, today=date(2026, 12, 8))
            self.assertIn("2.60 บาท/หุ้น ≈ 6.5%", text)
            self.assertIsNone(rd.dividend_line("NONE.BK", 40.0, path=path))

    def test_forward_pe_above_pe_blocks_growth_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write(tmp, {"X.BK": ROW, "Y.BK": dict(ROW, forward_pe=8.0)})
            falling = rd.get_stock("X.BK", path)
            rising = rd.get_stock("Y.BK", path)
            self.assertTrue(rd.earnings_expected_to_fall(falling))
            self.assertLess(rd.growth_score("X.BK", falling)[0], rd.growth_score("Y.BK", rising)[0])
            self.assertTrue(any("Forward P/E" in f for f in
                                rd.quality_flags("X.BK", falling, date(2026, 12, 8))))

    def test_row_before_results_deadline_is_flagged_and_not_used(self):
        today = date(2026, 12, 8)  # Q3 deadline was 2026-11-14
        with tempfile.TemporaryDirectory() as tmp:
            path = write(tmp, {"OLD.BK": dict(ROW, as_of="2026-10-21"),
                               "NEW.BK": dict(ROW, as_of="2026-11-20")})
            old, new = rd.get_stock("OLD.BK", path), rd.get_stock("NEW.BK", path)
            self.assertTrue(rd.predates_latest_results(old, today=today))
            self.assertFalse(rd.predates_latest_results(new, today=today))
            # Using the bot's statement date gives the same answer.
            self.assertTrue(rd.predates_latest_results(old, date(2026, 9, 30), today))
            blank = dict.fromkeys(["trailing_pe", "price_to_book", "return_on_equity",
                                   "return_on_assets", "net_margin_ttm"])
            self.assertEqual(rd.fill_valuation_gaps("OLD.BK", dict(blank), path, today), [])
            self.assertNotEqual(rd.fill_valuation_gaps("NEW.BK", dict(blank), path, today), [])
            self.assertIn("ก่อนงบไตรมาสล่าสุด",
                          rd.dividend_line("OLD.BK", 38.2, date(2026, 9, 30), path, today))

    def test_latest_filed_quarter(self):
        self.assertEqual(rd.latest_filed_quarter(date(2026, 12, 8))[0], date(2026, 9, 30))
        self.assertEqual(rd.latest_filed_quarter(date(2026, 11, 10))[0], date(2026, 6, 30))
        self.assertEqual(rd.latest_filed_quarter(date(2027, 3, 5))[0], date(2026, 12, 31))


if __name__ == '__main__':
    unittest.main()


class PartialFetchCacheTests(unittest.TestCase):
    def test_empty_statements_retry_and_expire_quickly(self):
        full = ticker_with_profits([40, 52, 30, 30, 20])

        class Empty:
            quarterly_income_stmt = pd.DataFrame()
            quarterly_cashflow = full.quarterly_cashflow
            quarterly_balance_sheet = full.quarterly_balance_sheet
            info = {}

        fa._analyze_fundamentals_for_day.cache_clear()
        with patch('yfinance.Ticker', side_effect=[Empty(), Empty(), Empty(), full]), \
                patch.object(fa, '_last_close', return_value=50.0), \
                patch.object(fa.time, 'sleep') as sleep:
            first = fa._analyze_fundamentals_for_day('RL.BK', '2026-12-08')
            self.assertTrue(first['fetch_incomplete'])
            self.assertIn('ไม่ครบ', first['summary'])
            self.assertEqual(sleep.call_count, 2)  # retried twice
            # Served from cache while fresh...
            self.assertIs(fa._analyze_fundamentals_for_day('RL.BK', '2026-12-08'), first)
            # ...but refetched once the short expiry passes.
            with patch.object(fa.time, 'monotonic',
                              return_value=fa.time.monotonic() + fa._INCOMPLETE_CACHE_SECONDS + 1):
                second = fa._analyze_fundamentals_for_day('RL.BK', '2026-12-08')
        self.assertFalse(second['fetch_incomplete'])
        self.assertIn('QoQ', second['summary'])
        fa._analyze_fundamentals_for_day.cache_clear()

    def test_complete_result_is_cached_for_the_day(self):
        fa._analyze_fundamentals_for_day.cache_clear()
        with patch('yfinance.Ticker', return_value=ticker_with_profits([40, 52, 30, 30, 20])) as t, \
                patch.object(fa, '_last_close', return_value=50.0):
            a = fa._analyze_fundamentals_for_day('OK.BK', '2026-12-08')
            with patch.object(fa.time, 'monotonic', return_value=fa.time.monotonic() + 86000):
                b = fa._analyze_fundamentals_for_day('OK.BK', '2026-12-08')
        self.assertIs(a, b)
        self.assertEqual(t.call_count, 1)
        fa._analyze_fundamentals_for_day.cache_clear()


class IntradayBarTests(unittest.TestCase):
    def frame(self, last_day):
        days = pd.bdate_range(end=last_day, periods=30)
        return pd.DataFrame({"Close": [38.0 + i * 0.01 for i in range(30)]}, index=days)

    def test_live_bar_is_split_out_during_trading_hours(self):
        import bot
        from datetime import datetime
        frame = self.frame("2026-12-08")
        completed, live = bot._split_intraday_bar(frame, datetime(2026, 12, 8, 10, 32))
        self.assertEqual(completed.index[-1].strftime("%Y-%m-%d"), "2026-12-04")
        self.assertEqual(live[0], "2026-12-08")
        self.assertAlmostEqual(live[1], frame["Close"].iloc[-1])

    def test_evening_keeps_todays_bar_as_close(self):
        import bot
        from datetime import datetime
        frame = self.frame("2026-12-08")
        completed, live = bot._split_intraday_bar(frame, datetime(2026, 12, 8, 19, 30))
        self.assertIsNone(live)
        self.assertEqual(len(completed), len(frame))
