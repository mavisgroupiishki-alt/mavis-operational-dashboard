from pathlib import Path
import unittest


class SalesSummaryPlansTest(unittest.TestCase):
    def test_sales_top_summary_uses_saved_plans_for_finance_and_sales(self):
        source = Path("app/static/app.js").read_text()

        self.assertIn("function salesSummaryMetric", source)
        self.assertIn('getPlan("sales","sales_amount")', source)
        self.assertNotIn("function contractorPlan", source)
        self.assertIn('salesSummaryMetric("Общая сумма поступлений",financial.incoming,"money",0,incomingRevenueCaption(),false,"incoming")', source)
        self.assertIn('salesSummaryMetric("Чистая выручка с хвостом",cleanRevenue,"money",cleanRevenuePlan,cleanRevenueCaption(),true,"clean")', source)
        self.assertIn('salesSummaryMetric("Чистая выручка периода — без хвоста",cleanRevenuePeriod,"money",0,"Поступления минус подрядчики и возвраты текущего периода",false,"clean")', source)
        self.assertIn("function carryoverMetric", source)
        self.assertIn('salesSummaryMetric("Корректировка фактического подрядчика"', source)
        self.assertIn("function contractorCashCarryoverMetric", source)
        self.assertIn('salesSummaryMetric("Переходящий остаток подрядчиков"', source)
        self.assertIn("cash.manual_reconciled", source)
        self.assertIn('false,"contractor_cash_carryover"', source)
        self.assertIn("Оплаты в периоде", source)
        self.assertIn("Требуют ручной проверки", source)
        self.assertIn("function commissionCorrectionMetric", source)
        self.assertIn("Фактический подрядчик ещё не зафиксирован", source)
        self.assertIn("Корректировок пока нет", source)
        carryover = source.split("function carryoverMetric()", 1)[1].split("function commissionCorrectionMetric()", 1)[0]
        commission = source.split("function commissionCorrectionMetric()", 1)[1].split("function preplanSummaryMetric", 1)[0]
        self.assertNotIn("if(net===null)return", carryover)
        self.assertNotIn("if(!rows.length)return", commission)
        self.assertIn('salesSummaryMetric("Подрядчики",contractors,"money",0,contractorCaption(),false,"contractor")', source)
        self.assertIn('financeValue("contractor_amount")', source)
        self.assertIn('salesSummaryMetric("Фактические выплаты подрядчикам",bankContractors', source)
        self.assertIn('salesSummaryMetric("Продажи месяца",x.sales,"num",salesPlan)', source)


if __name__ == "__main__":
    unittest.main()
