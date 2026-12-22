"""Exact arithmetic and coverage checks for ECB reference observations."""

from io import StringIO
from unittest import TestCase

from investing_os.ecb import read_reference_rates, reference_rate


HEADER = "FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE\n"
ROWS = "D,USD,EUR,SP00,A,2025-01-02,1.0321\nD,GBP,EUR,SP00,A,2025-01-02,0.83118\n"


class ReferenceRatesTests(TestCase):
    def rate(self, rows, day="2025-01-02"):
        return reference_rate(read_reference_rates(StringIO(HEADER + rows)), "USD", "GBP", day)

    def test_independent_ecb_published_reference_sample(self):
        result = self.rate(ROWS)
        self.assertEqual(result["target_per_source"], "0.8053289409940897199883732196492588")
        self.assertEqual(result["source_units_per_eur"], "1.0321")
        self.assertEqual(result["target_units_per_eur"], "0.83118")
        self.assertEqual(result["provider"], "Source: ECB statistics")
        second_day = "D,USD,EUR,SP00,A,2025-01-06,1.0426\nD,GBP,EUR,SP00,A,2025-01-06,0.83098\n"
        result = self.rate(ROWS + second_day, "2025-01-06")
        self.assertEqual(result["target_per_source"], "0.7970266641089583732975254172261654")

    def test_missing_dates_are_not_filled(self):
        self.assertIsNone(self.rate(ROWS, "2025-01-04")["target_per_source"])
        self.assertEqual(self.rate(ROWS.splitlines()[0] + "\n")["status"], "unavailable")

    def test_corrections_are_visible_on_reimport_and_duplicate_rows_fail(self):
        self.assertNotEqual(self.rate(ROWS)["target_per_source"],
                            self.rate(ROWS.replace("0.83118", "0.83119"))["target_per_source"])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.rate(ROWS + ROWS.splitlines()[0] + "\n")

    def test_wrong_dimensions_and_bad_value_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "daily EUR"):
            self.rate(ROWS.replace("D,USD", "M,USD"))
        with self.assertRaisesRegex(ValueError, "invalid rate"):
            self.rate(ROWS.replace("1.0321", "NaN"))
