import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from release_outcomes import outcome, windows

COLUMNS = ("SKU", "Product Type Identifier", "Units", "Developer Proceeds", "Currency of Proceeds",
           "Apple Identifier", "Customer Price", "Parent Identifier", "Subscription")


class ReleaseOutcomeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.before, self.after = windows("2026-12-01T05:00:00Z", 14)
        for day in self.before + self.after:
            self.write(day)

    def write(self, day, *rows):
        lines = ["\t".join(COLUMNS), *("\t".join(row) for row in rows)]
        (self.root / f"{day}.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def app(self, kind, units, app_id="10", sku="app"):
        return (sku, kind, units, "0.00", "USD", app_id, "0.00", " ", " ")

    def purchase(self, units, proceeds, price, subscription=" ", parent="app"):
        return ("item", "IAY", units, proceeds, "GBP", "77", price, parent, subscription)

    def test_windows_use_pacific_release_day_and_exclude_it(self):
        self.assertEqual(self.before[-1].isoformat(), "2026-11-29")
        self.assertEqual(self.after[0].isoformat(), "2026-12-01")
        self.assertEqual((len(self.before), len(self.after)), (14, 14))

    def test_other_apps_and_updates_are_not_downloads(self):
        self.write(self.before[0], self.app("1F", "2"))
        self.write(self.after[0], self.app("1", "3"), self.app("3F", "4"), self.app("7", "50"),
                   self.app("1", "9", app_id="20", sku="other"), self.purchase("1", "5.00", "7.99", parent="other"))
        result = outcome("10", "2.0", "2026-12-01T05:00:00Z", 14, self.root)
        self.assertEqual(result["before"]["first_downloads"], 2)
        self.assertEqual(result["after"]["first_downloads"], 3)
        self.assertEqual(result["after"]["redownloads"], 4)
        self.assertEqual(result["after"]["purchases"], 0)
        self.assertEqual(result["after"]["proceeds"], {})

    def test_new_purchases_stay_apart_from_renewals_trials_and_refunds(self):
        self.write(self.after[0], self.app("1", "1"), self.purchase("2", "6.35", "7.99", "New"),
                   self.purchase("1", "6.35", "7.99", "Renewal"), self.purchase("1", "0.00", "0.00", "New"),
                   self.purchase("-1", "6.35", "-7.99"))
        after = outcome("10", "2.0", "2026-12-01T05:00:00Z", 14, self.root)["after"]
        self.assertEqual((after["purchases"], after["renewals"], after["free_starts"], after["refunds"]), (2, 1, 1, 1))
        self.assertEqual(after["proceeds"], {"GBP": 12.7})

    def test_missing_day_marks_result_partial(self):
        self.write(self.after[0], self.app("1", "1"))
        (self.root / f"{self.after[3]}.tsv").unlink()
        result = outcome("10", "2.0", "2026-12-01T05:00:00Z", 14, self.root)
        self.assertTrue(result["partial"])
        self.assertEqual(result["missing_days"], [self.after[3].isoformat()])


if __name__ == "__main__":
    unittest.main()
