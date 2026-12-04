import asyncio
from dataclasses import replace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app import main


class CleanRevenuePresentationTests(unittest.TestCase):
    def test_actual_contractor_requires_an_explicit_choice(self):
        with open("app/static/index.html", encoding="utf-8") as page:
            html = page.read()
        with open("app/static/app.js", encoding="utf-8") as script:
            js = script.read()

        self.assertIn('<option value="" selected disabled>Выберите подрядчика</option>', html)
        self.assertIn('$("#actualContractor").value=""', js)
        self.assertIn('!payload.contractor', js)

        with self.assertRaises(main.HTTPException) as raised:
            asyncio.run(main.save_actual_contractor_fact(main.ActualContractorFactBody(
                salesDealId="42", contractor="  ", actualAmount=500,
            )))
        self.assertEqual(raised.exception.status_code, 400)

    def test_dashboard_forwards_manual_contractor_fact_to_payment_ledger(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {"ok": True, "factId": "15", "carryoverDelta": 700}
        session = MagicMock(); session.post = AsyncMock(return_value=response)
        context = MagicMock(); context.__aenter__ = AsyncMock(return_value=session); context.__aexit__ = AsyncMock(return_value=None)
        payload = {
            "salesDealId": "42", "productionDealId": "77", "contractor": "ВИАЛМИ",
            "actualAmount": 500, "factDate": "2026-12-03", "reason": "Выплата по банку",
        }
        with (
            patch.object(main, "settings", replace(main.settings, clean_revenue_url="https://example.test/api/integrations/operations/clean-revenue", clean_revenue_token="test")),
            patch.object(main.httpx, "AsyncClient", return_value=context),
            patch.object(main, "clean_revenue_cache", {"2026-12": {"status": "online"}}),
            patch.object(main, "clean_revenue_cache_time", {"2026-12": 12.0}),
        ):
            result = asyncio.run(main.submit_actual_contractor_fact(payload))

        self.assertEqual(result["factId"], "15")
        self.assertEqual(session.post.await_args.args[0], "https://example.test/api/operations/actual-contractor")
        self.assertEqual(session.post.await_args.kwargs["json"], payload)
        self.assertEqual(session.post.await_args.kwargs["headers"]["Authorization"], "Bearer test")
        self.assertEqual(main.clean_revenue_cache, {})

    def test_net_revenue_uses_schedule_and_shows_bank_payments_separately(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {"ok": True, "cleanRevenue": 63930, "contractorAmount": 4400,
            "contractorBankPaid": 8200, "contractorBankTransactions": [{"date": "2026-10-02", "counterparty": "ОСОС", "amount": 8200}]}
        session = MagicMock()
        session.get = AsyncMock(return_value=response)
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=session)
        context.__aexit__ = AsyncMock(return_value=None)
        with (patch.object(main, "settings", replace(main.settings, clean_revenue_url="https://example.test/finance", clean_revenue_token="test")),
              patch.object(main.httpx, "AsyncClient", return_value=context),
              patch.object(main, "clean_revenue_cache", {}),
              patch.object(main, "enrich_clean_revenue_deal_rows", new=AsyncMock(return_value=[]))):
            result = asyncio.run(main.load_clean_revenue("2026-10"))
        self.assertEqual(result["contractor_bank_paid"], 8200)
        self.assertEqual(result["contractor_amount"], 4400)
        self.assertEqual(result["incoming_amount"], 68330)
        self.assertEqual(result["value"], 63930)
        self.assertEqual(result["deal_basis_value"], 63930)
        self.assertEqual(result["contractor_bank_transactions"][0]["counterparty"], "ОСОС")

    def test_documented_returns_are_preserved_separately_from_net_revenue(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "ok": True, "cleanRevenue": 900, "contractorAmount": 0,
            "returnsAmount": 3000,
            "returnsInPeriod": [{"date": "2026-11-23", "counterparty": "Игинтол", "amount": 3000}],
        }
        session = MagicMock(); session.get = AsyncMock(return_value=response)
        context = MagicMock(); context.__aenter__ = AsyncMock(return_value=session); context.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(main, "settings", replace(main.settings, clean_revenue_url="https://example.test/finance", clean_revenue_token="test")),
            patch.object(main.httpx, "AsyncClient", return_value=context),
            patch.object(main, "clean_revenue_cache", {}),
            patch.object(main, "enrich_clean_revenue_deal_rows", new=AsyncMock(return_value=[])),
        ):
            result = asyncio.run(main.load_clean_revenue("2026-11"))

        self.assertEqual(result["value"], 900)
        self.assertEqual(result["incoming_amount"], 900)
        self.assertEqual(result["returns_amount"], 3000)
        self.assertEqual(result["returns_in_period"], [{"date": "2026-11-23", "counterparty": "Игинтол", "amount": 3000.0}])

    def test_contractor_cash_carryover_stays_separate_from_revenue_carryover(self):
        payload = {"contractorCashCarryover": {
            "periodStart": "2026-12-01", "asOf": "2026-12-03",
            "openingAmount": 600, "paidInPeriod": 200, "closingAmount": 400,
            "rows": [{
                "scheduleId": "s-1", "dealId": "44", "dealTitle": "План подрядчика",
                "contractor": "ВиАлМи", "plannedDate": "2026-10-20", "planned": 500,
                "paidBeforePeriod": 100, "paidInPeriod": 0, "remaining": 400,
                "status": "Частично погашен",
            }],
            "outsidePayments": [{
                "date": "2026-12-03", "contractor": "ВиАлМи", "amount": 200,
                "plannedDate": "2026-12-12", "dealId": "45", "dealTitle": "Будущий план",
                "status": "План позже",
            }],
        }}
        with patch.object(main.client, "webhook", "https://portal.bitrix24.by/rest/1/token/"):
            result = main.clean_revenue_contractor_cash_carryover(payload)

        self.assertTrue(result["available"])
        self.assertEqual(result["opening_amount"], 600.0)
        self.assertEqual(result["closing_amount"], 400.0)
        self.assertEqual(result["rows"][0]["paid_before_period"], 100.0)
        self.assertEqual(result["rows"][0]["url"], "https://portal.bitrix24.by/crm/deal/details/44/")
        self.assertEqual(result["outside_payments"][0]["planned_date"], "2026-12-12")

    def test_actual_contractor_delta_is_added_only_in_the_fact_month(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "ok": True,
            "cleanRevenue": 400,
            "cleanRevenuePeriod": 400,
            "cleanRevenueWithCarryover": 1100,
            "carryoverCredit": 700,
            "carryoverDebit": 0,
            "carryoverNet": 700,
            "carryoverRows": [{
                "factId": "f-1", "dealId": "42", "date": "2026-12-10",
                "originPaymentDate": "2026-11-18", "managerId": "7", "managerName": "Анна",
                "contractor": "ВИАЛМИ", "planReserve": 1200, "actualAmount": 500,
                "eventKind": "initial", "delta": 700,
            }],
            "contractorAmount": 1200,
        }
        session = MagicMock(); session.get = AsyncMock(return_value=response)
        context = MagicMock(); context.__aenter__ = AsyncMock(return_value=session); context.__aexit__ = AsyncMock(return_value=None)
        enriched = [{
            "fact_id": "f-1", "deal_id": "42", "date": "2026-12-10", "delta": 700,
            "commission_correction": 42, "commission_rate": 6,
        }]
        with (
            patch.object(main, "settings", replace(main.settings, clean_revenue_url="https://example.test/finance", clean_revenue_token="test")),
            patch.object(main.httpx, "AsyncClient", return_value=context),
            patch.object(main, "clean_revenue_cache", {}),
            patch.object(main, "enrich_clean_revenue_deal_rows", new=AsyncMock(return_value=[])),
            patch.object(main, "enrich_carryover_commission_rows", new=AsyncMock(return_value=enriched)),
        ):
            result = asyncio.run(main.load_clean_revenue("2026-12"))

        self.assertEqual(result["clean_revenue_period"], 400)
        self.assertEqual(result["carryover_credit"], 700)
        self.assertEqual(result["value"], 1100)
        self.assertEqual(result["commission_correction"], 42)

    def test_commission_rate_is_snapshotted_when_a_fact_first_appears(self):
        rows = [{
            "fact_id": "fact-1", "deal_id": "42", "date": "2026-12-10", "delta": 700,
            "manager_id": "7", "manager_name": "Анна", "origin_payment_date": "2026-11-18",
        }]
        config = {"plan": 1000, "rates_enabled": True, "expert_rate": 2, "base": 0}
        ledger = [{"amount": 1000, "category": "warm", "approved": True}]
        storage = MagicMock()
        storage.get_setting.side_effect = lambda key, default=None: (
            config if key == main.payroll_settings_key("7", "2026-11") else
            ledger if key == main.payroll_ledger_key("7", "2026-11") else default
        )
        with (
            patch.object(main.client, "meta", new=AsyncMock(return_value={"sources": {"1": "Входящий"}, "users": {"7": "Анна"}})),
            patch.object(main.client, "deal_list", new=AsyncMock(return_value=[{"ID": "42", "ASSIGNED_BY_ID": "7", "SOURCE_ID": "1"}])),
            patch.object(main, "storage", storage),
        ):
            enriched = asyncio.run(main.enrich_carryover_commission_rows("2026-12", rows))

        self.assertEqual(enriched[0]["commission_rate"], 4.0)
        self.assertEqual(enriched[0]["commission_correction"], 28.0)
        storage.set_setting.assert_called_once_with(main.commission_correction_snapshot_key("fact-1"), {
            "rate": 4.0, "category": "warm", "manager_id": "7", "manager_name": "Анна", "origin_month": "2026-11",
        })

    def test_outdated_saved_finance_snapshot_is_not_hydrated_after_formula_change(self):
        async def exercise():
            task = main.schedule_clean_revenue_refresh("2026-11")
            self.assertIsNotNone(task)
            await task

        stale = {"status": "online", "value": 106929.0, "calculation_version": "old-formula"}
        current = {"status": "online", "value": 101999.0, "calculation_version": main.CLEAN_REVENUE_CALCULATION_VERSION}
        with (
            patch.object(main, "clean_revenue_cache", {}),
            patch.object(main, "clean_revenue_cache_time", {}),
            patch.object(main, "clean_revenue_tasks", {}),
            patch.object(main, "clean_revenue_failures", {}),
            patch.object(main.storage, "get_setting", return_value=stale),
            patch.object(main.storage, "set_setting"),
            patch.object(main, "load_clean_revenue", new=AsyncMock(return_value=current)),
            patch.object(main, "broadcast", new=AsyncMock()),
        ):
            asyncio.run(exercise())
            self.assertEqual(main.clean_revenue_cache["2026-11"]["value"], 101999.0)

    def test_missing_bank_data_is_not_displayed_as_zero(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {"ok": True, "cleanRevenue": 100, "contractorAmount": 10}
        session = MagicMock(); session.get = AsyncMock(return_value=response)
        context = MagicMock(); context.__aenter__ = AsyncMock(return_value=session); context.__aexit__ = AsyncMock(return_value=None)
        with (patch.object(main, "settings", replace(main.settings, clean_revenue_url="https://example.test/finance", clean_revenue_token="test")),
              patch.object(main.httpx, "AsyncClient", return_value=context),
              patch.object(main, "clean_revenue_cache", {}),
              patch.object(main, "enrich_clean_revenue_deal_rows", new=AsyncMock(return_value=[]))):
            result = asyncio.run(main.load_clean_revenue("2026-10"))
        self.assertIsNone(result["contractor_bank_paid"])
        self.assertEqual(result["value"], 100)
        self.assertEqual(result["incoming_amount"], 110)

    def test_finance_overdue_rows_are_normalized_and_linked_to_bitrix_deals(self):
        payload = {"overdueScheduleRows": [
            {"scheduleId": "11", "dealId": "44", "dealTitle": "Просрочено", "stageName": "Договор", "date": "2026-09-17", "planned": "1200", "bankConfirmed": 100, "manualConfirmed": "50", "remaining": "1050"},
            {"scheduleId": "bad", "dealId": "not-a-deal", "date": "2026-09-17", "remaining": "100"},
        ]}
        with patch.object(main.client, "webhook", "https://portal.bitrix24.by/rest/1/token/"):
            rows = main.clean_revenue_overdue_rows(payload)

        self.assertEqual(rows, [{
            "deal_id": "44", "deal_title": "Просрочено", "stage": "Договор", "date": "2026-09-17",
            "planned": 1200.0, "bank_confirmed": 100.0, "manual_confirmed": 50.0, "remaining": 1050.0,
            "url": "https://portal.bitrix24.by/crm/deal/details/44/",
        }])

    def test_deal_linked_finance_is_classified_without_proportional_allocation(self):
        payload = {"dealRevenueRows": [{
            "dealId": "44", "dealTitle": "Сделка партнёра", "bankConfirmed": 1200,
            "manualConfirmed": 0, "contractorApplied": 200, "cleanRevenue": 1000,
        }]}
        rows = main.clean_revenue_deal_rows(payload)
        meta = {
            "users": {"7": "Ирина"},
            "sources": {"22": "Партнёрка Белтехэкспертиза"},
            "enums": {main.F_DEAL_CLIENT_TYPE: {"1": "Новый клиент"}},
        }
        deal = {
            "ID": "44", "CATEGORY_ID": 0, "DATE_CREATE": "2026-09-11T10:00:00+03:00",
            "SOURCE_ID": "22", main.F_DEAL_CLIENT_TYPE: "1", "ASSIGNED_BY_ID": "7",
        }
        with (
            patch.object(main.client, "meta", new=AsyncMock(return_value=meta)),
            patch.object(main.client, "deal_list", new=AsyncMock(return_value=[deal])),
        ):
            enriched = asyncio.run(main.enrich_clean_revenue_deal_rows("2026-09", rows))

        self.assertEqual(enriched[0]["clean_revenue"], 1000.0)
        self.assertEqual(enriched[0]["group"], "Холодные продажи")
        self.assertEqual(enriched[0]["period_type"], "current")
        self.assertEqual(enriched[0]["manager"], "Ирина")

    def test_finance_rows_do_not_expose_an_unknown_manager_id_as_a_person(self):
        rows = main.clean_revenue_deal_rows({"dealRevenueRows": [{
            "dealId": "44", "dealTitle": "Платёж", "bankConfirmed": 1000,
            "manualConfirmed": 0, "contractorApplied": 0, "cleanRevenue": 1000,
        }]})
        deal = {
            "ID": "44", "CATEGORY_ID": 0, "DATE_CREATE": "2026-09-11T10:00:00+03:00",
            "ASSIGNED_BY_ID": "2302",
        }
        with (
            patch.object(main.client, "meta", new=AsyncMock(return_value={"users": {}})),
            patch.object(main.client, "deal_list", new=AsyncMock(return_value=[deal])),
        ):
            enriched = asyncio.run(main.enrich_clean_revenue_deal_rows("2026-09", rows))

        self.assertEqual(enriched[0]["manager"], "")
        self.assertEqual(enriched[0]["manager_id"], "2302")

    def test_confirmed_receipts_are_derived_from_the_exact_deal_ledger(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "ok": True, "cleanRevenue": 700, "contractorAmount": 300,
            "dealRevenueRows": [{
                "dealId": "44", "dealTitle": "Платёж", "bankConfirmed": 800,
                "manualConfirmed": 200, "contractorApplied": 300, "cleanRevenue": 700,
            }],
        }
        session = MagicMock(); session.get = AsyncMock(return_value=response)
        context = MagicMock(); context.__aenter__ = AsyncMock(return_value=session); context.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(main, "settings", replace(main.settings, clean_revenue_url="https://example.test/finance", clean_revenue_token="test")),
            patch.object(main.httpx, "AsyncClient", return_value=context),
            patch.object(main, "clean_revenue_cache", {}),
            patch.object(main, "enrich_clean_revenue_deal_rows", new=AsyncMock(return_value=[])),
            patch.object(main, "enrich_carryover_commission_rows", new=AsyncMock(return_value=[])),
        ):
            result = asyncio.run(main.load_clean_revenue("2026-09"))

        self.assertEqual(result["incoming_amount"], 1000.0)

    def test_payment_rows_keep_the_ledger_date_for_weekly_net_revenue(self):
        payload = {"paymentRevenueRows": [{
            "dealId": "44", "dealTitle": "Сделка партнёра", "date": "2026-09-11",
            "bankConfirmed": 1200, "manualConfirmed": 0, "contractorApplied": 200,
            "cleanRevenue": 1000,
        }, {"dealId": "bad", "date": "2026-09-12"}]}

        self.assertEqual(main.clean_revenue_payment_rows(payload), [{
            "deal_id": "44", "deal_title": "Сделка партнёра", "date": "2026-09-11",
            "bank_confirmed": 1200.0, "manual_confirmed": 0.0,
            "contractor_applied": 200.0, "clean_revenue": 1000.0,
        }])

    def test_operational_snapshot_derives_confirmed_incoming_from_finance_ledger(self):
        snap = {
            "sales": {
                "overall": {
                    "total": {"metrics": {"sales_amount": 44640.0, "sales": 14, "average_check": 3188.57}}
                }
            }
        }
        finance = {"status": "online", "value": 33890.0, "contractor_amount": 10750.0}

        with (
            patch.object(main, "_apply_runtime", return_value=snap),
            patch.object(main, "cached_clean_revenue", return_value=finance),
            patch.object(main, "schedule_clean_revenue_refresh"),
        ):
            result = asyncio.run(main.operational_snapshot({}, {}, "2026-09"))

        metrics = result["sales"]["overall"]["total"]["metrics"]
        self.assertEqual(metrics["sales_amount"], 44640.0)
        self.assertEqual(metrics["average_check"], 3188.57)
        self.assertEqual(result["clean_revenue"]["incoming_amount"], 44640.0)

    def test_operational_snapshot_never_waits_for_clean_revenue_network(self):
        finance = {"status": "online", "value": 33925.0, "contractor_amount": 8000.0, "incoming_amount": 41925.0, "contractor_bank_paid": 9000.0}
        with (
            patch.object(main, "_apply_runtime", return_value={"sales": {"overall": {"total": {"metrics": {}}}}}),
            patch.object(main, "cached_clean_revenue", return_value=finance),
            patch.object(main, "schedule_clean_revenue_refresh"),
            patch.object(main, "load_clean_revenue", new=AsyncMock(side_effect=AssertionError("network must be background only"))),
        ):
            result = asyncio.run(main.operational_snapshot({}, {}, "2026-09"))

        self.assertEqual(result["clean_revenue"]["value"], 33925.0)

    def test_old_bank_based_snapshot_is_recalculated_using_schedule(self):
        finance = {"status": "stale", "value": 32925.0, "contractor_amount": 8000.0,
                   "incoming_amount": 41925.0, "contractor_bank_paid": 9000.0}
        with (patch.object(main, "_apply_runtime", return_value={"sales": {"overall": {"total": {"metrics": {}}}}}),
              patch.object(main, "cached_clean_revenue", return_value=finance),
              patch.object(main, "schedule_clean_revenue_refresh")):
            result = asyncio.run(main.operational_snapshot({}, {}, "2026-09"))
        self.assertEqual(result["clean_revenue"]["value"], 33925.0)

    def test_failed_finance_refresh_uses_cooldown_before_retrying(self):
        async def exercise():
            task = main.schedule_clean_revenue_refresh("2026-09")
            await task
            return main.schedule_clean_revenue_refresh("2026-09")

        with (
            patch.object(main, "clean_revenue_cache", {}),
            patch.object(main, "clean_revenue_cache_time", {}),
            patch.object(main, "clean_revenue_tasks", {}),
            patch.object(main, "clean_revenue_failures", {}),
            patch.object(main.storage, "get_setting", return_value={}),
            patch.object(main, "load_clean_revenue", new=AsyncMock(return_value={"status": "unavailable", "reason": "source_timeout"})),
        ):
            second_task = asyncio.run(exercise())

        self.assertIsNone(second_task)

    def test_finance_refreshes_again_after_one_minute(self):
        async def exercise():
            task = main.schedule_clean_revenue_refresh("2026-09")
            self.assertIsNotNone(task)
            await task

        refreshed = {"status": "online", "value": 73280.0, "contractor_amount": 10000.0}
        with (
            patch.object(main, "clean_revenue_cache", {"2026-09": {"status": "online", "value": 72030.0}}),
            patch.object(main, "clean_revenue_cache_time", {"2026-09": 939.0}),
            patch.object(main, "clean_revenue_tasks", {}),
            patch.object(main, "clean_revenue_failures", {}),
            patch.object(main.time, "monotonic", return_value=1000.0),
            patch.object(main, "load_clean_revenue", new=AsyncMock(return_value=refreshed)) as load,
            patch.object(main, "broadcast", new=AsyncMock()),
        ):
            asyncio.run(exercise())

        load.assert_awaited_once_with("2026-09")


if __name__ == "__main__":
    unittest.main()
