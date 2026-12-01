"""Checks for the research-assistant data file and its LINE commands."""
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

import research_data as rd

TODAY = date(2026, 12, 1)


def write(tmp, stocks, schema=1):
    path = Path(tmp) / "research.json"
    path.write_text(json.dumps({"schema_version": schema, "generated_at": "2026-12-01",
                                "stocks": stocks}), encoding="utf-8")
    return path


GOOD = {"as_of": "2026-11-20", "price": 10, "pe": 10, "pb": 1, "roe": 0.15, "roa": 0.06,
        "debt_to_equity": 0.5, "net_margin": 0.12, "fcf_ttm_thb": 1e9,
        "payout_ratio": 0.6, "dividend_yield": 0.05, "div_growth_1y": 0.05,
        "eps_growth_3y_forecast": 0.09}


class ResearchDataTests(unittest.TestCase):
    def test_bundled_file_loads(self):
        data = rd.load_research()
        self.assertIsNotNone(data)
        self.assertIn("PTT.BK", data["stocks"])

    def test_missing_or_bad_file_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(rd.load_research(Path(tmp) / "nope.json"))
            self.assertIsNone(rd.load_research(write(tmp, {}, schema=2)))

    def test_missing_values_are_not_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write(tmp, {"XYZ.BK": {"as_of": "2026-11-20", "dividend_yield": 0.06}})
            row = rd.get_stock("XYZ.BK", path)
            self.assertEqual(rd.dividend_score("XYZ.BK", row), (1, 1))

    def test_non_finite_and_bool_values_are_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.json"
            path.write_text('{"schema_version":1,"stocks":{"A.BK":{"as_of":"2026-11-20",'
                            '"pe":NaN,"roe":true}}}', encoding="utf-8")
            row = rd.get_stock("A.BK", path)
            self.assertIsNone(row["pe"])
            self.assertIsNone(row["roe"])

    def test_flags_for_overpayout_and_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write(tmp, {"X.BK": dict(GOOD, payout_ratio=1.2, as_of="2026-08-01")})
            flags = rd.quality_flags("X.BK", rd.get_stock("X.BK", path), TODAY)
            self.assertTrue(any("payout" in f for f in flags))
            self.assertTrue(any("ข้อมูลเก่า" in f for f in flags))

    def test_bank_skips_debt_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write(tmp, {"KTB.BK": dict(GOOD, debt_to_equity=9.0)})
            row = rd.get_stock("KTB.BK", path)
            self.assertEqual(rd.dividend_score("KTB.BK", row), (4, 4))
            self.assertFalse(any("หนี้" in f for f in rd.quality_flags("KTB.BK", row, TODAY)))

    def test_fill_only_gaps_and_only_when_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write(tmp, {"X.BK": GOOD, "OLD.BK": dict(GOOD, as_of="2026-01-01")})
            valuation = {"trailing_pe": 30.0, "price_to_book": None,
                         "return_on_equity": None, "return_on_assets": None,
                         "net_margin_ttm": None}
            filled = rd.fill_valuation_gaps("X.BK", valuation, path, TODAY)
            self.assertEqual(valuation["trailing_pe"], 30.0)
            self.assertEqual(valuation["price_to_book"], 1.0)
            self.assertNotIn("trailing_pe", filled)
            blank = dict.fromkeys(valuation)
            self.assertEqual(rd.fill_valuation_gaps("OLD.BK", blank, path, TODAY), [])

    def test_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write(tmp, {"X.BK": GOOD})
            self.assertIn("ปันผลสม่ำเสมอ", rd.research_command("ข้อมูลวิจัย", path, TODAY))
            self.assertIn("ข้อมูลวิจัย X", rd.research_command("ข้อมูลวิจัย x", path, TODAY))
            self.assertIn("ยังไม่มีข้อมูล", rd.research_command("ข้อมูลวิจัย ZZZ", path, TODAY))
            self.assertIn("ไม่ถูกต้อง", rd.research_command("ข้อมูลวิจัย a;b", path, TODAY))
            self.assertIsNone(rd.research_command("ดูพอร์ต", path, TODAY))


if __name__ == "__main__":
    unittest.main()
