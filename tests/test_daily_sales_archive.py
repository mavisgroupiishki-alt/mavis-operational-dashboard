import tempfile
import asyncio
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import app.main as main
from app.daily_sales import archive_snapshot
from app.storage import Storage


def test_telegram_schedule_uses_18_on_weekdays_and_17_on_friday():
    timezone = ZoneInfo("Europe/Minsk")
    assert main._scheduled_report_due(datetime(2026, 10, 8, 18, 0, tzinfo=timezone))
    assert not main._scheduled_report_due(datetime(2026, 10, 8, 18, 15, tzinfo=timezone))
    assert main._scheduled_report_due(datetime(2026, 10, 9, 17, 0, tzinfo=timezone))
    assert not main._scheduled_report_due(datetime(2026, 10, 9, 18, 0, tzinfo=timezone))
    assert not main._scheduled_report_due(datetime(2026, 10, 10, 18, 0, tzinfo=timezone))


def test_weekly_telegram_schedule_uses_friday_at_17():
    timezone = ZoneInfo("Europe/Minsk")
    assert main._scheduled_weekly_report_due(datetime(2026, 10, 9, 17, 0, tzinfo=timezone))
    assert not main._scheduled_weekly_report_due(datetime(2026, 10, 9, 17, 15, tzinfo=timezone))
    assert not main._scheduled_weekly_report_due(datetime(2026, 10, 8, 17, 0, tzinfo=timezone))


def test_manual_weekly_report_uses_monday_for_a_selected_friday():
    assert main.weekly_report_monday(date(2026, 11, 27)).isoformat() == "2026-11-23"


def test_ekaterina_is_added_to_bitrix_sales_department_without_removing_existing_departments(monkeypatch):
    class BitrixStub:
        def __init__(self):
            self.updated = []

        async def list_all(self, method, _params):
            if method == "user.get":
                return [{"ID": "41", "NAME": "Екатерина", "UF_DEPARTMENT": ["8"]}]
            if method == "department.get":
                return [{"ID": "12", "NAME": "Продажи"}]
            raise AssertionError(method)

        async def call(self, method, params):
            self.updated.append((method, params))
            return {"result": True}

    with tempfile.TemporaryDirectory() as directory:
        storage = Storage(Path(directory) / "dashboard.sqlite3")
        bitrix = BitrixStub()
        monkeypatch.setattr(main, "storage", storage)
        monkeypatch.setattr(main, "client", bitrix)
        monkeypatch.setattr(main, "settings", replace(main.settings, bitrix_webhook="https://example.bitrix24.ru/rest/"))

        asyncio.run(main.ensure_ekaterina_in_sales_department())

    assert bitrix.updated == [("user.update", {"ID": "41", "UF_DEPARTMENT": ["8", "12"]})]


def test_weekly_dashboard_metrics_use_only_monday_to_friday_and_prorate_plan(monkeypatch):
    with tempfile.TemporaryDirectory() as directory:
        storage = Storage(Path(directory) / "dashboard.sqlite3")
        storage.set_plans("2026-11", "sales", "overall", "", {"sales_amount": 110000})
        monkeypatch.setattr(main, "storage", storage)
        days_amount = [0] * 30
        days_sales = [0] * 30
        for day, amount, count in ((16, 5030, 5), (17, 3560, 4), (18, 3810, 5), (19, 9270, 10), (20, 2140, 2)):
            days_amount[day - 1] = amount
            days_sales[day - 1] = count
        result = main.weekly_dashboard_sales_metrics({
            "2026-11": {"sales": {"overall": {"total": {"days": {"sales_amount": days_amount, "sales": days_sales}}}}}
        }, "2026-11-16")

    assert result == {
        "week_start": "2026-11-16", "week_end": "2026-11-20",
        "sales_amount": 23810.0, "sales_count": 26, "weekly_plan": round(110000 * 5 / 21, 2),
    }


def test_weekly_snapshots_refresh_before_calculating_friday_metrics(monkeypatch):
    key = ("2026-11", "month", "", "")
    stale = {"sales": {"overall": {"total": {"days": {"sales_amount": [0] * 30}}}}}
    fresh = {"sales": {"overall": {"total": {"days": {"sales_amount": [0] * 26 + [1250] + [0] * 3}}}}}
    monkeypatch.setattr(main, "cache", {key: stale})

    async def refresh_snapshot(month, period, force=False, **_kwargs):
        assert (month, period, force) == ("2026-11", "month", True)
        return fresh

    monkeypatch.setattr(main, "ensure_snapshot", refresh_snapshot)
    snapshots = asyncio.run(main._weekly_dashboard_snapshots("2026-11-23"))

    assert snapshots["2026-11"] is fresh


def test_daily_sales_archive_keeps_first_snapshot_for_a_day():
    with tempfile.TemporaryDirectory() as directory:
        storage = Storage(Path(directory) / "dashboard.sqlite3")
        first, created = storage.save_daily_sales_archive(
            "2026-10-06", {"date": "2026-10-06", "leads": {"total": 7}}, "2026-10-07T00:10:00+03:00"
        )
        second, created_again = storage.save_daily_sales_archive(
            "2026-10-06", {"date": "2026-10-06", "leads": {"total": 99}}, "2026-10-07T00:20:00+03:00"
        )

        assert created is True
        assert created_again is False
        assert second == first
        assert storage.daily_sales_archive("2026-10-06") == first


def test_past_day_reads_archive_without_requesting_bitrix(monkeypatch):
    with tempfile.TemporaryDirectory() as directory:
        storage = Storage(Path(directory) / "dashboard.sqlite3")
        archived = archive_snapshot(
            {"ok": True, "date": "2026-10-06", "leads": {"total": 7}}, "2026-10-07T00:10:00+03:00"
        )
        storage.save_daily_sales_archive("2026-10-06", archived, "2026-10-07T00:10:00+03:00")
        monkeypatch.setattr(main, "storage", storage)

        async def no_bitrix(*args, **kwargs):
            raise AssertionError("Bitrix must not be requested for an archived day")

        monkeypatch.setattr(main, "_load_daily_sales_live", no_bitrix)
        assert asyncio.run(main.load_daily_sales("2026-10-06")) == archived


def test_empty_archive_is_rebuilt_after_its_manager_scope_changes(monkeypatch):
    main.daily_sales_cache.clear()
    main.daily_sales_cache_time.clear()
    with tempfile.TemporaryDirectory() as directory:
        storage = Storage(Path(directory) / "dashboard.sqlite3")
        storage._set("team", {"managers": ["Анастасия Кузьмина"], "experts": []})
        archived = archive_snapshot({
            "ok": True,
            "date": "2026-10-26",
            "scope": {"managers": ["Роман Авсеенко"]},
            "leads": {"total": 0},
            "deals": {"total": 0},
            "calls": {"total": 0},
        }, "2026-10-27T00:10:00+03:00")
        storage.save_daily_sales_archive("2026-10-26", archived, "2026-10-27T00:10:00+03:00")
        monkeypatch.setattr(main, "storage", storage)

        async def bitrix_report(_selected_date, force=False):
            assert force is True
            return {
                "ok": True,
                "date": "2026-10-26",
                "scope": {"managers": ["Анастасия Кузьмина"]},
                "leads": {"total": 2},
                "deals": {"total": 1},
                "calls": {"total": 3},
            }

        monkeypatch.setattr(main, "_load_daily_sales_live", bitrix_report)
        result = asyncio.run(main.load_daily_sales("2026-10-26"))
        saved = storage.daily_sales_archive("2026-10-26")

    assert result["calls"]["total"] == 3
    assert result["snapshot"]["message"] == "Архив пересобран после изменения состава менеджеров."
    assert saved["report"]["scope"]["managers"] == ["Анастасия Кузьмина"]
    assert saved["original_report"]["scope"]["managers"] == ["Роман Авсеенко"]


def test_past_day_without_archive_is_marked_as_current_bitrix_data(monkeypatch):
    with tempfile.TemporaryDirectory() as directory:
        storage = Storage(Path(directory) / "dashboard.sqlite3")
        monkeypatch.setattr(main, "storage", storage)

        async def bitrix_report(*args, **kwargs):
            return {"ok": True, "date": "2026-10-06", "leads": {"total": 7}}

        monkeypatch.setattr(main, "_load_daily_sales_live", bitrix_report)
        result = asyncio.run(main.load_daily_sales("2026-10-06"))
        assert result["snapshot"]["mode"] == "historical_live"


def test_daily_sales_report_does_not_wait_for_finance(monkeypatch):
    main.daily_sales_cache.clear()
    main.daily_sales_cache_time.clear()

    async def bitrix_report(*args, **kwargs):
        return {"ok": True, "date": "2026-10-07", "leads": {"total": 7}}

    async def finance_call(*args, **kwargs):
        raise AssertionError("daily CRM report must not wait for finance")

    monkeypatch.setattr(main, "build_daily_sales_report", bitrix_report)
    monkeypatch.setattr(main, "load_clean_revenue_day", finance_call)
    monkeypatch.setattr(main, "load_clean_revenue_through", finance_call)

    result = asyncio.run(main._load_daily_sales_live("2026-10-07", force=True))

    assert result == {"ok": True, "date": "2026-10-07", "leads": {"total": 7}}


def test_live_daily_sales_uses_the_visible_roster_for_the_report_month(monkeypatch):
    main.daily_sales_cache.clear()
    main.daily_sales_cache_time.clear()
    with tempfile.TemporaryDirectory() as directory:
        storage = Storage(Path(directory) / "dashboard.sqlite3")
        storage._set("team", {"managers": ["Анастасия Кузьмина", "Игорь"], "experts": []})
        storage.set_team_member_hidden("2026-10", "manager", "Игорь", True)
        monkeypatch.setattr(main, "storage", storage)

        async def bitrix_report(_client, selected_date, _timezone, manager_names):
            assert selected_date == "2026-10-07"
            assert manager_names == ["Анастасия Кузьмина"]
            return {"ok": True, "date": selected_date, "leads": {"total": 7}}

        monkeypatch.setattr(main, "build_daily_sales_report", bitrix_report)
        result = asyncio.run(main._load_daily_sales_live("2026-10-07", force=True))

    assert result["leads"]["total"] == 7


def test_daily_sales_finance_loads_after_the_crm_report(monkeypatch):
    main.daily_sales_finance_cache.clear()
    main.daily_sales_finance_cache_time.clear()

    async def clean_revenue(day):
        assert day == "2026-10-07"
        return {"status": "online", "value": 1250.50, "incoming_amount": 1450.50}

    async def month_revenue(month, report_at):
        assert month == "2026-10"
        assert report_at.date().isoformat() == "2026-10-07"
        return {"status": "online", "value": 5200.0}

    monkeypatch.setattr(main, "load_clean_revenue_day", clean_revenue)
    monkeypatch.setattr(main, "load_clean_revenue_through", month_revenue)
    monkeypatch.setattr(main, "_sales_plan_amount", lambda month: 135000.0)

    result = asyncio.run(main.load_daily_sales_finance("2026-10-07"))

    assert result == {
        "ok": True, "date": "2026-10-07",
        "clean_revenue": {"status": "online", "value": 1250.50, "incoming_amount": 1450.50},
        "month_clean_revenue": {"status": "online", "value": 5200.0},
        "sales_plan_amount": 135000.0,
    }
