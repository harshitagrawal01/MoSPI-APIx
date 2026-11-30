"""
Unit tests for:
  1. common/rules.py (The Strict Judge — accounting math, flight number, row verdict)
  2. common/patch_validator.py (The AST Security Guard — exact ast.dump fingerprinting)
"""

import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from common import rules
from common.patch_validator import validate_candidate_ast


class TestRulesJudge(unittest.TestCase):
    def setUp(self):
        self.base_date = date(2026, 11, 25)
        self.valid_row = {
            "record_id": "test-123",
            "extraction_timestamp": "2026-11-25T01:53:14+05:30",
            "source": "EaseMyTrip",
            "source_type": "OTA",
            "origin": "DEL",
            "destination": "BOM",
            "flight_date": "2026-12-02",
            "advance_purchase_window": "T+7",
            "carrier_name": "IndiGo",
            "carrier_code": "6E",
            "flight_number": "6E-990/6E-803",
            "stops": "1",
            "fare_class": "Economy",
            "base_fare": "4381",
            "taxes": "1720",
            "discount": "0",
            "total_fare": "6101",
            "currency": "INR",
            "status": "available",
        }

    def test_1_valid_verified_row_passes(self):
        verdict, reason = rules.row_verdict(self.valid_row, self.base_date)
        self.assertEqual(verdict, "good", f"Expected 'good' but got {verdict}: {reason}")

    def test_2_unaccounted_charge_math_mismatch_rejected(self):
        bad_row = dict(self.valid_row)
        # Base (4381) + Taxes (1720) = 6101, but Total is 6450 (₹349 missing from taxes)
        bad_row["total_fare"] = "6450"
        verdict, _ = rules.row_verdict(bad_row, self.base_date)
        self.assertEqual(verdict, "failed")

    def test_3_fake_placeholder_flight_number_rejected(self):
        bad_row = dict(self.valid_row)
        bad_row["flight_number"] = "XX-0000"
        verdict, _ = rules.row_verdict(bad_row, self.base_date)
        self.assertEqual(verdict, "failed")

    def test_4_confirmed_no_flights_accepted(self):
        nof_row = dict(self.valid_row)
        nof_row["status"] = "no_flights"
        nof_row["base_fare"] = "0"
        nof_row["taxes"] = "0"
        nof_row["total_fare"] = "0"
        verdict, _ = rules.row_verdict(nof_row, self.base_date)
        self.assertEqual(verdict, "no_flights")


class TestASTPatchValidator(unittest.TestCase):
    def setUp(self):
        self.base_code = """
import os
import re

def extract_flight_records(page):
    f = open("debug.html", "w")
    price = page.locator(".old-price").inner_text()
    return price
"""

    def test_5_safe_selector_patch_passes(self):
        cand = self.base_code.replace(".old-price", ".new-fare-box")
        ok, reason = validate_candidate_ast(self.base_code, cand)
        self.assertTrue(ok, reason)

    def test_6_sneaky_open_argument_modification_rejected(self):
        cand = self.base_code.replace('open("debug.html", "w")', 'open("/etc/passwd", "r")')
        ok, reason = validate_candidate_ast(self.base_code, cand)
        self.assertFalse(ok)
        self.assertIn("call:open", reason)

    def test_7_stealth_dunder_import_rejected(self):
        cand = self.base_code + '\n    __import__("o" + "s").system("whoami")\n'
        ok, reason = validate_candidate_ast(self.base_code, cand)
        self.assertFalse(ok)
        self.assertIn("call:__import__", reason)

    def test_8_env_exfiltration_rejected(self):
        cand = self.base_code + '\n    secret = os.environ.get("NVIDIA_API_KEY")\n'
        ok, reason = validate_candidate_ast(self.base_code, cand)
        self.assertFalse(ok)
        self.assertIn("os.environ", reason)


if __name__ == "__main__":
    unittest.main(verbosity=2)
