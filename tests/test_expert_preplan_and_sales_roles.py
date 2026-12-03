import unittest
from pathlib import Path

from app.metrics import derive_production_period, filter_prod_details


class ExpertPreplanAndSalesRolesTests(unittest.TestCase):
    def test_expert_preplan_uses_expected_close_month_not_the_report_range(self):
        production = {"production_at_month_start": {"count": 0}}
        details = {
            "new": [], "closed": [], "returns": [], "dormant": [], "returned": [],
            "dormant_to_production": [], "dormant_to_return": [], "dormant_entered_since_month_start": [],
            "overdue": [], "active_missing_expected": [], "active_missing_service": [],
            "active_missing_expert": [], "closed_without_act": [],
            "active": [
                {"id": "dec-ekaterina", "expert": "Екатерина", "amount": 1200,
                 "expected_close": "2026-12-20T00:00:00+03:00"},
                {"id": "jan-ekaterina", "expert": "Екатерина", "amount": 900,
                 "expected_close": "2027-01-05T00:00:00+03:00"},
                {"id": "dec-elena", "expert": "Елена", "amount": 700,
                 "expected_close": "2026-12-02T00:00:00+03:00"},
            ],
        }

        result = derive_production_period(
            "2026-12", "week", "Europe/Minsk", production, details,
        )

        self.assertIsNotNone(result)
        derived, derived_details = result
        self.assertEqual(derived["kpi"]["preplan_count"], 2)
        self.assertEqual(derived["kpi"]["preplan_amount"], 1900)
        ekaterina = next(row for row in derived["experts"] if row["name"] == "Екатерина")
        self.assertEqual(ekaterina["preplan_count"], 1)
        self.assertEqual(ekaterina["preplan_amount"], 1200)
        self.assertEqual([row["id"] for row in derived_details["preplan"]], ["dec-ekaterina", "dec-elena"])
        self.assertEqual(
            [row["id"] for row in filter_prod_details(derived_details, "preplan_amount", expert="Екатерина")],
            ["dec-ekaterina"],
        )

    def test_sales_breakdown_renders_manager_expert_and_combined_totals(self):
        source = (Path(__file__).parents[1] / "app" / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn("function salesPeopleByRole()", source)
        self.assertIn("Отдел продаж — итого", source)
        self.assertIn("Эксперты в продажах — итого", source)
        self.assertIn("Итого: оба отдела", source)


if __name__ == "__main__":
    unittest.main()
