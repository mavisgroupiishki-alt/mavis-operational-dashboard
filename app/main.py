import asyncio
import hashlib
import hmac
import json
import logging
import copy
import math
import re
import secrets
import time
from calendar import monthrange
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, HTTPException, Query, Request
import httpx
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .bitrix import BitrixClient
from .metrics import dormant_group
from .bitrix_identity import BITRIX_SESSION_COOKIE, BitrixIdentity, application_token_fingerprint, director_ids, issue_session, portal_host, read_session
from .metrics import DEAL_SELECT, F_DEAL_CLIENT_TYPE, F_SERVICE, build_snapshot, build_trends_light, derive_production_period, enum_label, filter_prod_details, filter_sales_details, money, month_bounds, parse_dt, period_bounds, production_weekly_dynamics, sales_block, source_name, user_name, week_of_month
from .nps import NPS_GROUP_ID, aggregate_automatic_nps, automatic_nps_period
from .recovery import SEPTEMBER_2026_DORMANT_BASELINE, restore_confirmed_september_dormant_baseline, restore_missing_production_plan
from .demo import demo_snapshot
from .key_tasks import build_key_tasks, build_task_workspace
from .acts_experts import ACTS_PROJECT_ID, build_acts_experts_report, linked_deal_id, valid_month as valid_acts_month
from .daily_sales import (
    archive_snapshot,
    build_daily_sales_report,
    build_weekly_sales_report,
    corrected_archive_snapshot,
    daily_archive_due_date,
    daily_bounds,
    historical_live_snapshot,
    live_snapshot,
    should_rebuild_empty_archive,
)
from .production_date_confirmation import register as register_production_date_confirmation
from .acts_scan_requests import register as register_acts_scan_requests
from .personal_workspace import _comment_follow_up_date, build_personal_workday
from .sales_team import SALES_BI_MANAGERS
from .cabinet_ui import cabinet_html
from .cabinet_payroll import (
    register as register_cabinet_payroll,
    settings_key as payroll_settings_key,
    ledger_key as payroll_ledger_key,
    calculate as calculate_payroll,
)
from .settings import settings
from .storage import Storage
from .telegram_reports import (
    DailyReportTexts,
    ReportDeliveryError,
    WeeklyReportText,
    build_daily_report_texts,
    build_weekly_report_text,
    capture_dashboard_daily_reports,
    render_dashboard_weekly_reports,
    send_telegram_reports,
    send_telegram_weekly_report,
)

STATIC = Path(__file__).parent / "static"
storage = Storage(settings.data_dir / "mavis_dashboard_v2.sqlite3", settings.supabase_url, settings.supabase_key)
# Екатерина уже заведена в Bitrix24 под этим именем.  Миграция выполняется
# один раз, поэтому последующее ручное удаление в интерфейсе сохраняется.
storage.add_team_member_once("2026-11-add-ekaterina-sales", "manager", "Екатерина")
# Пользователь подтвердил тест еженедельного отчёта.  Не перезаписываем
# последующее ручное отключение рассылки.
storage.enable_weekly_reports_once("2026-11-enable-friday-sales-report")
client = BitrixClient(settings.bitrix_webhook)

cache = {}
detail_cache = {}
cache_time = {}
locks = {}
subscribers = set()
refresh_trigger = asyncio.Event()
last_error = None
sync_tasks = {}
trend_cache = {}
trend_cache_time = {}
clean_revenue_cache = {}
clean_revenue_cache_time = {}
clean_revenue_tasks = {}
clean_revenue_failures = {}
# v7 refreshes the persisted ledger enrichment after dismissed Bitrix users
# started being resolved by their real names.
CLEAN_REVENUE_CALCULATION_VERSION = "returns-period-v7"
telegram_bi_capture_lock = asyncio.Lock()
telegram_report_scheduler_task = None
logger = logging.getLogger(__name__)


class CabinetSalaryBody(BaseModel):
    user_id: str
    monthly_base: float = 0
    commission_percent: float = 0
    monthly_plan: float = 0


class CabinetActivityAction(BaseModel):
    activity_id: str
    action: str
CLEAN_REVENUE_REFRESH_SECONDS = 60
CLEAN_REVENUE_FAILURE_COOLDOWN_SECONDS = 300
# The payment-schedule ledger was introduced after these completed months.
# Keep their sales view faithful to the only available historic source:
# successful Bitrix deals and their OPPORTUNITY amount.
LEGACY_DEAL_AMOUNT_MONTHS = frozenset({"2026-07", "2026-08"})
previous_month_refresh_at = 0.0
PREVIOUS_MONTH_REFRESH_SECONDS = 60 * 60
DERIVED_RANGE_CACHE_LIMIT = 8
derived_range_cache_time = {}
# Employee workday: serve a recent authenticated snapshot immediately and refresh
# in background.  A slow Bitrix24 call must not block the whole browser page.
cabinet_workday_cache = {}
cabinet_workday_refresh_tasks = {}
cabinet_registry_cache = {}
cabinet_iso_call_alert_cache: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}
cabinet_iso_global_gap_cache: tuple[float, dict[str, Any]] | None = None
cabinet_iso_global_gap_task: asyncio.Task | None = None
cabinet_iso_global_gap_error: tuple[float, str] | None = None
cabinet_deal_analysis_tasks: dict[str, asyncio.Task] = {}
cabinet_deal_analysis_semaphore = asyncio.Semaphore(3)
cabinet_evening_report_task = None
jarvis_operations_cache = {}
jarvis_operations_cache_time = {}
automatic_nps_cache = {}
automatic_nps_cache_time = {}
automatic_nps_tasks = {}
AUTOMATIC_NPS_REFRESH_SECONDS = 15 * 60
KEY_TASKS_REFRESH_SECONDS = 5 * 60
KEY_TASKS_PERSISTED_STALE_SECONDS = 24 * 60 * 60
key_task_cache = {}
key_task_cache_time = {}
key_task_refresh_tasks = {}
task_link_deal_cache = {}
task_link_deal_cache_time = {}
TASK_LINK_DEAL_REFRESH_SECONDS = 5 * 60
key_task_users_cache = []
key_task_users_cache_time = 0.0
communication_gap_cache = {}
COMMUNICATION_GAP_REFRESH_SECONDS = 5 * 60
COMMUNICATION_GAP_DAYS = 14
acts_experts_cache = {}
acts_experts_cache_time = {}
ACTS_EXPERTS_REFRESH_SECONDS = 60
DAILY_SALES_REFRESH_SECONDS = 120
daily_sales_cache = {}
daily_sales_cache_time = {}
DAILY_SALES_FINANCE_REFRESH_SECONDS = 60
daily_sales_finance_cache = {}
daily_sales_finance_cache_time = {}
daily_sales_archive_locks = {}
DAILY_SALES_ARCHIVE_CHECK_SECONDS = 60


def current_month():
    return datetime.now(ZoneInfo(settings.timezone)).strftime("%Y-%m")


def _invalidate_daily_sales_cache(month: str | None = None) -> None:
    """Drop only live reports whose roster may have changed."""
    prefix = f"{month}-" if month else ""
    for day in tuple(daily_sales_cache):
        if not prefix or day.startswith(prefix):
            daily_sales_cache.pop(day, None)
            daily_sales_cache_time.pop(day, None)


async def enrich_acts_tasks_with_crm_close_dates(tasks: list[dict]) -> dict:
    """Attach linked deal close dates for the Acts report's month reconciliation."""
    deal_ids = {linked_deal_id(task) for task in tasks}
    deal_ids.discard("")
    if not deal_ids:
        return {"status": "not_linked", "linked_count": 0, "found_count": 0}
    try:
        deals = await asyncio.wait_for(
            client.deal_list({"@ID": sorted(deal_ids)}, ["ID", "CLOSEDATE"]),
            timeout=8,
        )
    except Exception:
        # Keep the task report available when CRM is slow; no task is excluded
        # until the linked deal was actually verified.
        return {"status": "unavailable", "linked_count": len(deal_ids), "found_count": 0}
    close_dates = {
        str(deal.get("ID") or ""): str(deal.get("CLOSEDATE") or "")
        for deal in deals or []
    }
    found_count = 0
    for task in tasks:
        deal_id = linked_deal_id(task)
        if deal_id and deal_id in close_dates:
            task["ACTS_DEAL_CLOSEDATE"] = close_dates[deal_id]
            found_count += 1
    return {"status": "online", "linked_count": len(deal_ids), "found_count": found_count}


async def load_acts_experts(month: str, force: bool = False) -> dict:
    """Return the live Acts project report without mixing it into KPI snapshot work."""
    selected_month = valid_acts_month(month, current_month())
    cached = acts_experts_cache.get(selected_month)
    if not force and cached and time.monotonic() - acts_experts_cache_time.get(selected_month, 0) < ACTS_EXPERTS_REFRESH_SECONDS:
        return cached
    stages_payload, tasks, meta = await asyncio.gather(
        client.call("task.stages.get", {"entityId": ACTS_PROJECT_ID}),
        client.acts_tasks_for_month(ACTS_PROJECT_ID, selected_month),
        client.meta(),
    )
    stages = stages_payload.get("result") or []
    if isinstance(stages, dict):
        stages = list(stages.values())
    crm_check = await enrich_acts_tasks_with_crm_close_dates(tasks)
    report = build_acts_experts_report(tasks, meta.get("users") or {}, stages, selected_month, client.portal)
    report["crm_check"] = crm_check
    report["generated_at"] = datetime.now(ZoneInfo(settings.timezone)).isoformat()
    report["refresh_seconds"] = ACTS_EXPERTS_REFRESH_SECONDS
    acts_experts_cache[selected_month] = report
    acts_experts_cache_time[selected_month] = time.monotonic()
    return report


async def _load_daily_sales_live(selected_date: str, force: bool = False) -> dict:
    """Load a bounded live report directly from Bitrix, independently from BI."""
    start, _ = daily_bounds(selected_date, settings.timezone)
    cache_key = start.date().isoformat()
    cached = daily_sales_cache.get(cache_key)
    if not force and cached and time.monotonic() - daily_sales_cache_time.get(cache_key, 0) < DAILY_SALES_REFRESH_SECONDS:
        return copy.deepcopy(cached)
    report = await build_daily_sales_report(
        client,
        cache_key,
        settings.timezone,
        storage.team_for_month(start.strftime("%Y-%m"))["managers"],
    )
    daily_sales_cache[cache_key] = report
    daily_sales_cache_time[cache_key] = time.monotonic()
    return copy.deepcopy(report)


async def archive_daily_sales(selected_date: str, captured_at: str | None = None) -> dict:
    """Create the one permitted immutable daily snapshot, if it is absent."""
    start, _ = daily_bounds(selected_date, settings.timezone)
    day = start.date().isoformat()
    lock = daily_sales_archive_locks.setdefault(day, asyncio.Lock())
    async with lock:
        existing = await asyncio.to_thread(storage.daily_sales_archive, day)
        if existing:
            return copy.deepcopy(existing["report"])
        captured_at = captured_at or datetime.now(ZoneInfo(settings.timezone)).isoformat()
        report = archive_snapshot(await _load_daily_sales_live(day, force=True), captured_at)
        saved, _ = await asyncio.to_thread(
            storage.save_daily_sales_archive, day, report, captured_at, settings.timezone
        )
        return copy.deepcopy(saved["report"])


async def load_daily_sales(selected_date: str, force: bool = False) -> dict:
    """Return live current-day data or the immutable archive for past days."""
    start, _ = daily_bounds(selected_date, settings.timezone)
    day = start.date().isoformat()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    if start.date() < today:
        archive = await asyncio.to_thread(storage.daily_sales_archive, day)
        if archive:
            managers = storage.team_for_month(start.strftime("%Y-%m"))["managers"]
            if should_rebuild_empty_archive(archive["report"], managers):
                try:
                    corrected_at = datetime.now(ZoneInfo(settings.timezone)).isoformat()
                    repaired = corrected_archive_snapshot(
                        await _load_daily_sales_live(day, force=True), corrected_at
                    )
                    saved = await asyncio.to_thread(
                        storage.correct_empty_daily_sales_archive, day, repaired, corrected_at
                    )
                    return copy.deepcopy(saved["report"])
                except Exception:
                    logger.exception("Daily sales archive repair failed for %s", day)
            return copy.deepcopy(archive["report"])
        return historical_live_snapshot(await _load_daily_sales_live(day, force=force))
    return live_snapshot(await _load_daily_sales_live(day, force=force))


async def load_daily_sales_finance(selected_date: str, force: bool = False) -> dict:
    """Load slow payment-ledger values separately from the CRM daily report."""
    start, _ = daily_bounds(selected_date, settings.timezone)
    day = start.date().isoformat()
    cached = daily_sales_finance_cache.get(day)
    if not force and cached and time.monotonic() - daily_sales_finance_cache_time.get(day, 0) < DAILY_SALES_FINANCE_REFRESH_SECONDS:
        return copy.deepcopy(cached)
    month = start.strftime("%Y-%m")
    daily_revenue, month_revenue = await asyncio.gather(
        load_clean_revenue_day(day),
        load_clean_revenue_through(month, start),
    )
    result = {
        "ok": True,
        "date": day,
        "clean_revenue": daily_revenue,
        "month_clean_revenue": month_revenue,
        "sales_plan_amount": _sales_plan_amount(month),
    }
    daily_sales_finance_cache[day] = result
    daily_sales_finance_cache_time[day] = time.monotonic()
    return copy.deepcopy(result)


def weekly_period(week_start: str) -> tuple[date, date]:
    """Return the inclusive Monday–Friday report period."""
    monday = date.fromisoformat(str(week_start or "")[:10])
    if monday.weekday() != 0:
        raise ValueError("Weekly report must start on Monday")
    return monday, monday + timedelta(days=4)


def weekly_report_monday(report_date: date) -> date:
    return report_date - timedelta(days=report_date.weekday())


def _month_business_days(month: str) -> int:
    year, month_number = (int(value) for value in month.split("-", 1))
    return sum(
        date(year, month_number, day).weekday() < 5
        for day in range(1, monthrange(year, month_number)[1] + 1)
    )


def weekly_dashboard_sales_metrics(snapshots: dict[str, dict], week_start: str) -> dict:
    """Sum successful-sales dashboard days for Monday through Friday only."""
    monday, friday = weekly_period(week_start)
    amount = 0.0
    count = 0.0
    for offset in range(5):
        report_day = monday + timedelta(days=offset)
        snapshot = snapshots.get(report_day.strftime("%Y-%m"))
        if not isinstance(snapshot, dict):
            raise ReportDeliveryError("Нет снимка дашборда для еженедельного отчёта")
        total = (((snapshot.get("sales") or {}).get("overall") or {}).get("total") or {})
        days = total.get("days") or {}
        amounts = days.get("sales_amount") or []
        counts = days.get("sales") or []
        index = report_day.day - 1
        try:
            amount += float(amounts[index] or 0)
            count += float(counts[index] or 0)
        except (IndexError, TypeError, ValueError) as exc:
            raise ReportDeliveryError("В дашборде нет дневных продаж для еженедельного отчёта") from exc
    weekly_plan = 0.0
    for offset in range(5):
        report_day = monday + timedelta(days=offset)
        month = report_day.strftime("%Y-%m")
        plan = _sales_plan_amount(month)
        if plan is None:
            raise ReportDeliveryError("Не задан план продаж для еженедельного отчёта")
        weekly_plan += plan / _month_business_days(month)
    return {
        "week_start": monday.isoformat(),
        "week_end": friday.isoformat(),
        "sales_amount": round(amount, 2),
        "sales_count": int(count),
        "weekly_plan": round(weekly_plan, 2),
    }


async def load_weekly_sales_finance(week_start: str) -> dict:
    """Load plan fact through the Friday of the selected work week."""
    _, friday = weekly_period(week_start)
    month = friday.strftime("%Y-%m")
    through = await load_clean_revenue_through(
        month, datetime(friday.year, friday.month, friday.day, tzinfo=ZoneInfo(settings.timezone))
    )
    return {
        "ok": True,
        "week_start": week_start,
        "week_end": friday.isoformat(),
        "month_clean_revenue": through,
        "sales_plan_amount": _sales_plan_amount(month),
    }


async def _weekly_dashboard_snapshots(week_start: str) -> dict[str, dict]:
    """Refresh all monthly snapshots before calculating a Monday–Friday report."""
    monday, friday = weekly_period(week_start)
    result: dict[str, dict] = {}
    months = {monday.strftime("%Y-%m"), friday.strftime("%Y-%m")}
    for month in months:
        try:
            result[month] = await ensure_snapshot(month, "month", force=True)
        except Exception as exc:
            raise ReportDeliveryError("Не удалось обновить данные дашборда перед еженедельным отчётом") from exc
    return result


def _key_task_cache_key(members):
    return ",".join(sorted(str(row.get("id") or "") for row in members if row.get("id")))


def _bitrix_deal_id_from_task_link(raw_url: str) -> str:
    """Return an ID only for a deal URL from this dashboard's Bitrix portal."""
    try:
        link = urlparse(str(raw_url or "").strip())
        portal = urlparse(client.portal)
    except (TypeError, ValueError):
        return ""
    if link.scheme not in {"http", "https"} or not link.hostname or link.hostname != portal.hostname:
        return ""
    match = re.search(r"/crm/deal/(?:details|show)/(\d+)(?:/|$)", link.path, re.IGNORECASE)
    return match.group(1) if match else ""


def _task_deal_preview(deal: dict, stage_names: dict[str, str], contact_names: dict[str, str]) -> dict:
    raw_amount = deal.get("OPPORTUNITY") or 0
    try:
        amount = float(raw_amount)
    except (TypeError, ValueError):
        amount = 0.0
    if not math.isfinite(amount):
        amount = 0.0
    contact_id = str(deal.get("CONTACT_ID") or "")
    client_name = str(deal.get("COMPANY_TITLE") or "").strip() or contact_names.get(contact_id, "")
    return {
        "id": str(deal.get("ID") or ""),
        "client": client_name or str(deal.get("TITLE") or "Сделка Bitrix24"),
        "amount": round(amount, 2),
        "stage": str(stage_names.get(str(deal.get("STAGE_ID") or "")) or deal.get("STAGE_ID") or "Не указана"),
    }


async def enrich_task_workspace_deal_links(workspace: dict) -> dict:
    """Attach small live CRM previews without making task loading depend on Bitrix."""
    tasks = list(workspace.get("tasks") or [])
    link_ids = {
        _bitrix_deal_id_from_task_link(link.get("url"))
        for task in tasks for link in (task.get("links") or [])
        if isinstance(link, dict)
    }
    link_ids.discard("")
    if not link_ids:
        return workspace
    now = time.monotonic()
    previews = {
        deal_id: task_link_deal_cache[deal_id]
        for deal_id in link_ids
        if deal_id in task_link_deal_cache
        and now - task_link_deal_cache_time.get(deal_id, 0) < TASK_LINK_DEAL_REFRESH_SECONDS
    }
    missing = sorted(link_ids - previews.keys())
    if missing:
        try:
            deals, meta = await asyncio.wait_for(asyncio.gather(
                client.deal_list({"@ID": missing}, ["ID", "TITLE", "OPPORTUNITY", "STAGE_ID", "COMPANY_TITLE", "CONTACT_ID"]),
                client.meta(),
            ), timeout=6)
            contact_ids = sorted({str(deal.get("CONTACT_ID") or "") for deal in deals or [] if not str(deal.get("COMPANY_TITLE") or "").strip() and deal.get("CONTACT_ID")})
            contact_names = {}
            if contact_ids:
                contacts = await asyncio.wait_for(client.list_all("crm.contact.list", {
                    "filter": {"@ID": contact_ids}, "select": ["ID", "NAME", "LAST_NAME", "SECOND_NAME"],
                }), timeout=4)
                contact_names = {
                    str(contact.get("ID") or ""): " ".join(str(contact.get(field) or "").strip() for field in ("NAME", "SECOND_NAME", "LAST_NAME")).strip()
                    for contact in contacts or []
                }
            stage_names = (meta or {}).get("statuses") or {}
            for deal in deals or []:
                deal_id = str(deal.get("ID") or "")
                if deal_id in link_ids:
                    preview = _task_deal_preview(deal, stage_names, contact_names)
                    previews[deal_id] = preview
                    task_link_deal_cache[deal_id] = preview
                    task_link_deal_cache_time[deal_id] = now
        except Exception:
            # A CRM delay must not make the task workspace blank. Cached previews
            # remain available; uncached cards continue to show their direct link.
            pass
    for task in tasks:
        links = []
        for link in task.get("links") or []:
            if not isinstance(link, dict):
                continue
            deal_id = _bitrix_deal_id_from_task_link(link.get("url"))
            links.append({**link, **({"deal": previews[deal_id]} if deal_id in previews else {})})
        task["links"] = links
    return workspace


async def enrich_automatic_nps_task_links(results: list[dict]) -> list[dict]:
    """Attach cached CRM context to NPS entries without delaying the dashboard."""
    rows = [
        row
        for result in results for expert in (result.get("experts") or {}).values()
        for row in (expert.get("tasks") or [])
    ]
    for row in rows:
        row["task_url"] = f"{client.portal}/workgroups/group/{NPS_GROUP_ID}/tasks/task/view/{row['id']}/"
    deal_ids = {str(row.get("deal_id") or "") for row in rows}
    deal_ids.discard("")
    if not deal_ids:
        return results

    now = time.monotonic()
    previews = {
        deal_id: task_link_deal_cache[deal_id]
        for deal_id in deal_ids
        if deal_id in task_link_deal_cache
        and now - task_link_deal_cache_time.get(deal_id, 0) < TASK_LINK_DEAL_REFRESH_SECONDS
    }
    missing = sorted(deal_ids - previews.keys())
    if missing:
        try:
            deals, meta = await asyncio.wait_for(asyncio.gather(
                client.deal_list({"@ID": missing}, ["ID", "TITLE", "OPPORTUNITY", "STAGE_ID", "COMPANY_TITLE", "CONTACT_ID"]),
                client.meta(),
            ), timeout=6)
            contact_ids = sorted({
                str(deal.get("CONTACT_ID") or "")
                for deal in deals or []
                if not str(deal.get("COMPANY_TITLE") or "").strip() and deal.get("CONTACT_ID")
            })
            contact_names = {}
            if contact_ids:
                contacts = await asyncio.wait_for(client.list_all("crm.contact.list", {
                    "filter": {"@ID": contact_ids}, "select": ["ID", "NAME", "LAST_NAME", "SECOND_NAME"],
                }), timeout=4)
                contact_names = {
                    str(contact.get("ID") or ""): " ".join(
                        str(contact.get(field) or "").strip()
                        for field in ("NAME", "SECOND_NAME", "LAST_NAME")
                    ).strip()
                    for contact in contacts or []
                }
            stage_names = (meta or {}).get("statuses") or {}
            for deal in deals or []:
                deal_id = str(deal.get("ID") or "")
                if deal_id in deal_ids:
                    preview = _task_deal_preview(deal, stage_names, contact_names)
                    previews[deal_id] = preview
                    task_link_deal_cache[deal_id] = preview
                    task_link_deal_cache_time[deal_id] = now
        except Exception:
            # NPS remains available even when live CRM context is temporarily slow.
            pass

    for row in rows:
        deal_id = str(row.get("deal_id") or "")
        if deal_id:
            row["deal_url"] = f"{client.portal}/crm/deal/details/{deal_id}/"
            if deal_id in previews:
                row["deal"] = previews[deal_id]
    return results


async def key_task_available_users():
    """Small, cached user list for the manual task-owner picker."""
    global key_task_users_cache, key_task_users_cache_time
    if key_task_users_cache and time.monotonic() - key_task_users_cache_time < 15 * 60:
        return list(key_task_users_cache)
    users = await client.list_all("user.get", {"FILTER": {"ACTIVE": True}})
    output = []
    for user in users or []:
        user_id = str(user.get("ID") or "").strip()
        name = " ".join(part for part in [user.get("NAME"), user.get("LAST_NAME")] if part).strip()
        if user_id and name:
            output.append({"id": user_id, "name": name})
    key_task_users_cache = sorted(output, key=lambda row: row["name"].casefold())
    key_task_users_cache_time = time.monotonic()
    return list(key_task_users_cache)


async def refresh_key_tasks(members, cache_key):
    """Compatibility cache refresh for dashboard-owned key tasks."""
    try:
        now = datetime.now(ZoneInfo(settings.timezone))
        payload = {
            "ok": True,
            "generated_at": now.isoformat(),
            "members": members,
            **build_key_tasks(storage.manual_key_tasks(), members, now, settings.timezone),
        }
        key_task_cache[cache_key] = payload
        key_task_cache_time[cache_key] = time.monotonic()
        await asyncio.to_thread(storage.set_key_task_cache, cache_key, payload)
        await broadcast({"type": "key-tasks"})
        return payload
    finally:
        key_task_refresh_tasks.pop(cache_key, None)


def schedule_key_tasks_refresh(members, cache_key):
    task = key_task_refresh_tasks.get(cache_key)
    if task and not task.done():
        return task
    task = asyncio.create_task(refresh_key_tasks(members, cache_key))
    key_task_refresh_tasks[cache_key] = task
    return task


def _automatic_nps_key(as_of=None, period="week"):
    as_of = as_of or datetime.now(ZoneInfo(settings.timezone))
    return f"{period}:{automatic_nps_period(as_of, settings.timezone, period)[0].date().isoformat()}"


def _automatic_nps_empty(as_of=None, status="updating", period="week"):
    period_start, period_end = automatic_nps_period(as_of, settings.timezone, period)
    result = {
        "status": status,
        "date_basis": "created_date",
        "period": period,
        "period_start": period_start.date().isoformat(),
        "period_end": (period_end - timedelta(days=1)).date().isoformat(),
        "overall": {"value": None, "count": 0},
        "experts": {},
        "fetched_task_count": 0,
        "completed_task_count": 0,
        "created_in_period_count": 0,
        "excluded_without_score": 0,
        "unmatched_expert_count": 0,
    }
    if period == "week":
        result.update(week_start=result["period_start"], week_end=result["period_end"], created_in_week_count=0)
    else:
        result.update(month_start=result["period_start"], month_end=result["period_end"], created_in_month_count=0)
    return result


def cached_automatic_nps(as_of=None, period="week"):
    cached = automatic_nps_cache.get(_automatic_nps_key(as_of, period))
    return dict(cached) if isinstance(cached, dict) else _automatic_nps_empty(as_of, period=period)


def schedule_automatic_nps_refresh(as_of=None):
    as_of = as_of or datetime.now(ZoneInfo(settings.timezone))
    periods = ("week", "month", "current_month")
    keys = {period: _automatic_nps_key(as_of, period) for period in periods}
    task_key = "|".join(keys.values())
    task = automatic_nps_tasks.get(task_key)
    if task and not task.done():
        return task
    if all(
        key in automatic_nps_cache
        and time.monotonic() - automatic_nps_cache_time.get(key, 0) < AUTOMATIC_NPS_REFRESH_SECONDS
        for key in keys.values()
    ):
        return None

    async def runner():
        try:
            bounds = [automatic_nps_period(as_of, settings.timezone, period) for period in periods]
            tasks = await client.tasks_for_group(NPS_GROUP_ID, min(start for start, _ in bounds), max(end for _, end in bounds))
            results = []
            for period in periods:
                result = aggregate_automatic_nps(tasks or [], as_of, settings.timezone, period=period)
                results.append(result)
            await enrich_automatic_nps_task_links(results)
            for period, result in zip(periods, results):
                automatic_nps_cache[keys[period]] = result
                automatic_nps_cache_time[keys[period]] = time.monotonic()
            await broadcast({"type": "refresh", "automatic_nps": list(keys.values())})
        except Exception:
            for period in periods:
                key = keys[period]
                previous = automatic_nps_cache.get(key)
                automatic_nps_cache[key] = {**previous, "status": "stale"} if isinstance(previous, dict) else _automatic_nps_empty(as_of, status="unavailable", period=period)
                automatic_nps_cache_time[key] = time.monotonic()
        finally:
            automatic_nps_tasks.pop(task_key, None)

    task = asyncio.create_task(runner())
    automatic_nps_tasks[task_key] = task
    return task


def prewarm_months(month: str) -> list[tuple[str, str]]:
    """The two periods users can open without a calendar selection."""
    year, number = (int(part) for part in month.split("-", 1))
    if number == 1:
        year, number = year - 1, 12
    else:
        number -= 1
    return [(month, "month"), (f"{year:04d}-{number:02d}", "month")]


def clean_revenue_period(month: str):
    try:
        year, number = (int(part) for part in month.split("-", 1))
        return f"{year:04d}-{number:02d}-01", f"{year:04d}-{number:02d}-{monthrange(year, number)[1]:02d}"
    except (TypeError, ValueError):
        return "", ""


def clean_revenue_overdue_rows(payload: dict) -> list[dict]:
    """Normalize finance-ledger arrears before exposing them to the browser."""
    portal = client.portal if str(client.webhook or "").startswith("https://") else ""
    rows = []
    for source in payload.get("overdueScheduleRows") or []:
        if not isinstance(source, dict):
            continue
        deal_id = str(source.get("dealId") or "").strip()
        schedule_id = str(source.get("scheduleId") or "").strip()
        pay_date = str(source.get("date") or "")[:10]
        try:
            remaining = float(source.get("remaining"))
            planned = float(source.get("planned") or 0)
            bank_confirmed = float(source.get("bankConfirmed") or 0)
            manual_confirmed = float(source.get("manualConfirmed") or 0)
        except (TypeError, ValueError):
            continue
        values = (remaining, planned, bank_confirmed, manual_confirmed)
        if not (deal_id.isdigit() and schedule_id and pay_date and remaining > 0 and all(math.isfinite(value) for value in values)):
            continue
        rows.append({
            "deal_id": deal_id,
            "deal_title": str(source.get("dealTitle") or f"Сделка №{deal_id}")[:500],
            "stage": str(source.get("stageName") or "—")[:500],
            "date": pay_date,
            "planned": round(max(0.0, planned), 2),
            "bank_confirmed": round(max(0.0, bank_confirmed), 2),
            "manual_confirmed": round(max(0.0, manual_confirmed), 2),
            "remaining": round(max(0.0, remaining), 2),
            "url": f"{portal}/crm/deal/details/{deal_id}/" if portal else "",
        })
    return sorted(rows, key=lambda row: (row["date"], row["deal_title"], row["deal_id"]))


def clean_revenue_deal_rows(payload: dict) -> list[dict]:
    """Normalize exact per-deal values emitted by the payment schedule."""
    rows = []
    for source in payload.get("dealRevenueRows") or []:
        if not isinstance(source, dict):
            continue
        deal_id = str(source.get("dealId") or "").strip()
        try:
            bank_confirmed = float(source.get("bankConfirmed") or 0)
            manual_confirmed = float(source.get("manualConfirmed") or 0)
            contractor_applied = float(source.get("contractorApplied") or 0)
            clean_revenue = float(source.get("cleanRevenue") or 0)
        except (TypeError, ValueError):
            continue
        values = (bank_confirmed, manual_confirmed, contractor_applied, clean_revenue)
        if not (deal_id.isdigit() and all(math.isfinite(value) for value in values)):
            continue
        rows.append({
            "deal_id": deal_id,
            "deal_title": str(source.get("dealTitle") or f"Сделка №{deal_id}")[:500],
            "bank_confirmed": round(bank_confirmed, 2),
            "manual_confirmed": round(manual_confirmed, 2),
            "contractor_applied": round(contractor_applied, 2),
            "clean_revenue": round(clean_revenue, 2),
        })
    return sorted(rows, key=lambda row: (row["deal_title"], row["deal_id"]))


def clean_revenue_payment_rows(payload: dict) -> list[dict]:
    """Normalize dated payment-ledger rows for the net weekly breakdown."""
    rows = []
    for source in payload.get("paymentRevenueRows") or []:
        if not isinstance(source, dict):
            continue
        deal_id = str(source.get("dealId") or "").strip()
        payment_date = str(source.get("date") or "")[:10]
        try:
            datetime.strptime(payment_date, "%Y-%m-%d")
            bank_confirmed = float(source.get("bankConfirmed") or 0)
            manual_confirmed = float(source.get("manualConfirmed") or 0)
            contractor_applied = float(source.get("contractorApplied") or 0)
            clean_revenue = float(source.get("cleanRevenue") or 0)
        except (TypeError, ValueError):
            continue
        values = (bank_confirmed, manual_confirmed, contractor_applied, clean_revenue)
        if not (deal_id.isdigit() and all(math.isfinite(value) for value in values)):
            continue
        rows.append({
            "deal_id": deal_id,
            "deal_title": str(source.get("dealTitle") or f"Сделка №{deal_id}")[:500],
            "date": payment_date,
            "bank_confirmed": round(bank_confirmed, 2),
            "manual_confirmed": round(manual_confirmed, 2),
            "contractor_applied": round(contractor_applied, 2),
            "clean_revenue": round(clean_revenue, 2),
        })
    return sorted(rows, key=lambda row: (row["date"], row["deal_title"], row["deal_id"]))


def clean_revenue_returns(payload: dict) -> list[dict]:
    """Normalize documented period returns for a separate dashboard card."""
    rows = []
    for source in payload.get("returnsInPeriod") or []:
        if not isinstance(source, dict):
            continue
        booked = str(source.get("date") or "")[:10]
        counterparty = str(source.get("counterparty") or "").strip()
        try:
            datetime.strptime(booked, "%Y-%m-%d")
            amount = float(source.get("amount"))
        except (TypeError, ValueError):
            continue
        if counterparty and math.isfinite(amount) and amount > 0:
            rows.append({"date": booked, "counterparty": counterparty[:500], "amount": round(amount, 2)})
    return sorted(rows, key=lambda row: (row["date"], row["counterparty"]))


def clean_revenue_contractor_cash_carryover(payload: dict) -> dict:
    """Normalize the separate cash tail of contractor payments for the UI."""
    source = payload.get("contractorCashCarryover")
    if not isinstance(source, dict) or source.get("available") is False:
        return {"available": False, "rows": [], "payments_in_period": [], "outside_payments": []}
    try:
        period_start = str(source.get("periodStart") or "")[:10]
        as_of = str(source.get("asOf") or "")[:10]
        datetime.strptime(period_start, "%Y-%m-%d")
        datetime.strptime(as_of, "%Y-%m-%d")
        opening = float(source.get("openingAmount") or 0)
        paid_in_period = float(source.get("paidInPeriod") or 0)
        closing = float(source.get("closingAmount") or 0)
    except (TypeError, ValueError):
        return {"available": False, "rows": [], "payments_in_period": [], "outside_payments": []}
    if not all(math.isfinite(value) and value >= 0 for value in (opening, paid_in_period, closing)):
        return {"available": False, "rows": [], "payments_in_period": [], "outside_payments": []}
    portal = client.portal if str(client.webhook or "").startswith("https://") else ""
    rows = []
    for item in source.get("rows") or []:
        if not isinstance(item, dict):
            continue
        planned_date = str(item.get("plannedDate") or "")[:10]
        try:
            datetime.strptime(planned_date, "%Y-%m-%d")
            planned = float(item.get("planned") or 0)
            paid_before = float(item.get("paidBeforePeriod") or 0)
            paid_current = float(item.get("paidInPeriod") or 0)
            remaining = float(item.get("remaining") or 0)
        except (TypeError, ValueError):
            continue
        values = (planned, paid_before, paid_current, remaining)
        if not all(math.isfinite(value) and value >= 0 for value in values):
            continue
        deal_id = str(item.get("dealId") or "").strip()
        rows.append({
            "schedule_id": str(item.get("scheduleId") or ""),
            "deal_id": deal_id,
            "deal_title": str(item.get("dealTitle") or "Без сделки")[:500],
            "contractor": str(item.get("contractor") or "Не указан")[:500],
            "planned_date": planned_date,
            "planned": round(planned, 2),
            "paid_before_period": round(paid_before, 2),
            "paid_in_period": round(paid_current, 2),
            "remaining": round(remaining, 2),
            "status": str(item.get("status") or "Ожидает выплату")[:100],
            "url": f"{portal}/crm/deal/details/{deal_id}/" if portal and deal_id.isdigit() else "",
        })
    outside_payments = []
    for item in source.get("outsidePayments") or []:
        if not isinstance(item, dict):
            continue
        booked = str(item.get("date") or "")[:10]
        planned_date = str(item.get("plannedDate") or "")[:10]
        try:
            datetime.strptime(booked, "%Y-%m-%d")
            if planned_date:
                datetime.strptime(planned_date, "%Y-%m-%d")
            amount = float(item.get("amount") or 0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(amount) or amount <= 0:
            continue
        deal_id = str(item.get("dealId") or "").strip()
        outside_payments.append({
            "date": booked,
            "planned_date": planned_date,
            "contractor": str(item.get("contractor") or item.get("counterparty") or "Подрядчик")[:500],
            "deal_id": deal_id,
            "deal_title": str(item.get("dealTitle") or "")[:500],
            "amount": round(amount, 2),
            "status": str(item.get("status") or "План не найден")[:100],
            "details": str(item.get("details") or "")[:500],
            "url": f"{portal}/crm/deal/details/{deal_id}/" if portal and deal_id.isdigit() else "",
        })
    payments_in_period = []
    for item in source.get("paymentsInPeriod") or []:
        if not isinstance(item, dict):
            continue
        booked = str(item.get("date") or "")[:10]
        planned_date = str(item.get("plannedDate") or "")[:10]
        try:
            datetime.strptime(booked, "%Y-%m-%d")
            if planned_date:
                datetime.strptime(planned_date, "%Y-%m-%d")
            amount = float(item.get("amount") or 0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(amount) or amount <= 0:
            continue
        deal_id = str(item.get("dealId") or "").strip()
        payments_in_period.append({
            "tx_id": str(item.get("txId") or ""),
            "date": booked,
            "planned_date": planned_date,
            "contractor": str(item.get("contractor") or "Подрядчик")[:500],
            "deal_id": deal_id,
            "deal_title": str(item.get("dealTitle") or "")[:500],
            "amount": round(amount, 2),
            "status": str(item.get("status") or "План не найден")[:100],
            "url": f"{portal}/crm/deal/details/{deal_id}/" if portal and deal_id.isdigit() else "",
        })
    return {
        "available": True,
        "manual_reconciled": bool(source.get("manualReconciled")),
        "snapshot_label": str(source.get("snapshotLabel") or "")[:200],
        "period_start": period_start,
        "as_of": as_of,
        "opening_amount": round(opening, 2),
        "paid_in_period": round(paid_in_period, 2),
        "closing_amount": round(closing, 2),
        "rows": sorted(rows, key=lambda row: (row["planned_date"], row["contractor"], row["schedule_id"])),
        "payments_in_period": sorted(payments_in_period, key=lambda row: (row["date"], row["contractor"], row["tx_id"], row["planned_date"])),
        "outside_payments": sorted(outside_payments, key=lambda row: (row["date"], row["contractor"])),
    }


def clean_revenue_carryover_rows(payload: dict) -> list[dict]:
    """Normalize immutable actual-contractor deltas for dashboard drill-down.

    These entries are booked in the month the production fact was entered, not
    retroactively in the month of the client's receipt.
    """
    portal = client.portal if str(client.webhook or "").startswith("https://") else ""
    rows = []
    for source in payload.get("carryoverRows") or []:
        if not isinstance(source, dict):
            continue
        deal_id = str(source.get("dealId") or "").strip()
        booked = str(source.get("date") or "")[:10]
        try:
            datetime.strptime(booked, "%Y-%m-%d")
            delta = float(source.get("delta"))
            reserve = float(source.get("planReserve") or 0)
            actual = float(source.get("actualAmount") or 0)
        except (TypeError, ValueError):
            continue
        if not (deal_id.isdigit() and math.isfinite(delta) and math.isfinite(reserve) and math.isfinite(actual) and abs(delta) > 0.009):
            continue
        rows.append({
            "fact_id": str(source.get("factId") or ""),
            "deal_id": deal_id,
            "date": booked,
            "event_kind": str(source.get("eventKind") or "initial")[:100],
            "contractor": str(source.get("contractor") or "Не указан")[:500],
            "plan_reserve": round(reserve, 2),
            "actual_amount": round(actual, 2),
            "delta": round(delta, 2),
            "manager_id": str(source.get("managerId") or ""),
            "manager_name": str(source.get("managerName") or ""),
            "origin_payment_date": str(source.get("originPaymentDate") or "")[:10],
            "url": f"{portal}/crm/deal/details/{deal_id}/" if portal else "",
        })
    return sorted(rows, key=lambda row: (row["date"], row["fact_id"]))


def commission_correction_snapshot_key(fact_id: str) -> str:
    return f"commission_correction_snapshot_v1:{fact_id}"


async def enrich_carryover_commission_rows(month: str, rows: list[dict]) -> list[dict]:
    """Attach a reproducible *preview* of manager commission corrections.

    The correction uses the payroll rules and approved ledger from the month of
    the original client payment.  When that month has no saved payroll setup,
    no amount is invented: the row remains visible with an explicit reason.
    """
    if not rows:
        return []
    deal_ids = list(dict.fromkeys(row["deal_id"] for row in rows if row.get("deal_id")))
    try:
        meta = await client.meta()
        deals = []
        for offset in range(0, len(deal_ids), 50):
            deals.extend(await client.deal_list({"@ID": deal_ids[offset:offset + 50]}, DEAL_SELECT) or [])
        by_id = {str(deal.get("ID") or ""): deal for deal in deals}
    except Exception:
        meta, by_id = {}, {}

    payroll_cache: dict[tuple[str, str], dict] = {}
    result = []
    for row in rows:
        deal = by_id.get(row["deal_id"]) or {}
        manager_id = str(row.get("manager_id") or deal.get("ASSIGNED_BY_ID") or "")
        manager_name = str(row.get("manager_name") or user_name(meta, manager_id) or "")
        source = source_name(meta, deal) if deal else ""
        category = "cold" if any(token in str(source).casefold() for token in ("холод", "cold")) else "warm"
        origin_month = str(row.get("origin_payment_date") or "")[:7] or month
        preview_rate = None
        preview_amount = None
        preview_reason = "Не определён менеджер продажи"
        fact_id = str(row.get("fact_id") or "")
        snapshot = storage.get_setting(commission_correction_snapshot_key(fact_id), None) if fact_id else None
        if isinstance(snapshot, dict) and isinstance(snapshot.get("rate"), (int, float)):
            preview_rate = float(snapshot["rate"])
            preview_amount = round(float(row["delta"]) * preview_rate / 100, 2)
            preview_reason = "Зафиксированная ставка месяца первоначальной оплаты"
            result.append({
                **row,
                "manager_id": str(snapshot.get("manager_id") or manager_id),
                "manager_name": str(snapshot.get("manager_name") or manager_name),
                "commission_category": str(snapshot.get("category") or category),
                "commission_rate": preview_rate,
                "commission_correction": preview_amount,
                "commission_note": preview_reason,
            })
            continue
        if manager_id:
            key = (manager_id, origin_month)
            if key not in payroll_cache:
                config = storage.get_setting(payroll_settings_key(manager_id, origin_month), None)
                ledger = storage.get_setting(payroll_ledger_key(manager_id, origin_month), [])
                if isinstance(config, dict):
                    payroll_cache[key] = calculate_payroll(
                        origin_month, config, ledger if isinstance(ledger, list) else [], [],
                    )
                else:
                    payroll_cache[key] = {}
            payroll = payroll_cache[key]
            if payroll.get("rates_enabled"):
                preview_rate = float(payroll["cold_rate"] if category == "cold" else payroll["warm_rate"])
                preview_amount = round(float(row["delta"]) * preview_rate / 100, 2)
                preview_reason = "Предварительно: ставка из сохранённого расчёта месяца первоначальной оплаты"
                if fact_id:
                    storage.set_setting(commission_correction_snapshot_key(fact_id), {
                        "rate": preview_rate,
                        "category": category,
                        "manager_id": manager_id,
                        "manager_name": manager_name,
                        "origin_month": origin_month,
                    })
                    preview_reason = "Зафиксированная ставка месяца первоначальной оплаты"
            else:
                preview_reason = "В месяце первоначальной оплаты не зафиксирована активная шкала комиссии"
        result.append({
            **row,
            "manager_id": manager_id,
            "manager_name": manager_name,
            "commission_category": category,
            "commission_rate": preview_rate,
            "commission_correction": preview_amount,
            "commission_note": preview_reason,
        })
    return result


async def enrich_clean_revenue_deal_rows(month: str, rows: list[dict]) -> list[dict]:
    """Attach the dashboard's exact sales-group classification to ledger rows."""
    if not rows:
        return []
    month_start, _, _, _ = month_bounds(month, settings.timezone)
    deal_ids = list(dict.fromkeys(row["deal_id"] for row in rows))
    try:
        meta = await client.meta()
        raw_deals = []
        for offset in range(0, len(deal_ids), 50):
            raw_deals.extend(await client.deal_list({"@ID": deal_ids[offset:offset + 50]}, DEAL_SELECT) or [])
        deals = {str(deal.get("ID") or ""): deal for deal in raw_deals}
    except Exception:
        # Financial values stay valid even if the CRM lookup is briefly down;
        # the browser will show them as not yet classified instead of guessing.
        deals = {}
        meta = {}

    enriched = []
    for row in rows:
        deal = deals.get(row["deal_id"]) or {}
        created = parse_dt(deal.get("DATE_CREATE"), month_start.tzinfo)
        category_id = int(deal.get("CATEGORY_ID") or 0) if deal else None
        source = source_name(meta, deal) if deal else ""
        client_type = enum_label(meta, F_DEAL_CLIENT_TYPE, deal.get(F_DEAL_CLIENT_TYPE)) if deal else ""
        source_missing = not str(deal.get("SOURCE_ID") or "").strip() and not str(deal.get("SOURCE_DESCRIPTION") or "").strip()
        group = sales_block(client_type, source, source_missing=source_missing) if category_id == 0 else "Не распределено"
        period_type = "current" if created and month_start <= created else "previous"
        manager_id = str(deal.get("ASSIGNED_BY_ID") or "").strip()
        manager_name = user_name(meta, manager_id) if manager_id else ""
        # `user_name` returns the ID as a diagnostic fallback. A numeric ID is
        # not a usable employee label and must not become a financial owner.
        if manager_name == manager_id or manager_name == "Не указан":
            manager_name = ""
        enriched.append({
            **row,
            "group": group if deal else "Не распределено",
            "period_type": period_type,
            "manager": manager_name if deal else "",
            "manager_id": manager_id if deal else "",
            "source": source,
            "client_type": client_type or "Не указан",
            "url": f"{client.portal}/crm/deal/details/{row['deal_id']}/" if deal else "",
        })
    return enriched


async def load_clean_revenue(month: str):
    """Fetch the single financial source of truth without exposing it to the browser."""
    if not settings.clean_revenue_url or not settings.clean_revenue_token:
        return {"status": "not_configured", "value": None}
    target = urlparse(settings.clean_revenue_url)
    if target.scheme != "https" or not target.netloc:
        return {"status": "invalid_configuration", "value": None}
    date_from, date_to = clean_revenue_period(month)
    if not date_from:
        return {"status": "invalid_period", "value": None}
    cached = clean_revenue_cache.get(month)
    if cached and time.monotonic() - clean_revenue_cache_time.get(month, 0) < 60:
        return cached
    try:
        # The payment ledger reconciles stage history and contractor allocations.
        # It is materially heavier than the regular KPI snapshot, but its result
        # is cached below, so allow the first monthly calculation to finish.
        async with httpx.AsyncClient(timeout=75.0, follow_redirects=False) as session:
            response = await session.get(
                settings.clean_revenue_url,
                params={"date_from": date_from, "date_to": date_to, "include_overdue": "0"},
                headers={"Authorization": f"Bearer {settings.clean_revenue_token}", "Accept": "application/json"},
            )
        try:
            payload = response.json()
        except ValueError:
            return {"status": "unavailable", "value": None, "reason": "source_invalid_json"}
        if response.status_code != 200:
            source_reason = str(payload.get("reason") or "")
            source_method = str(payload.get("method") or "")
            safe_methods = {"batch", "crm.category.list", "crm.deal.list", "crm.stagehistory.list", "entity.item.get"}
            if source_reason == "BitrixCallError" and source_method in safe_methods:
                safe_suffix = f"_bitrix_{source_method.replace('.', '_')}"
            else:
                safe_suffix = f"_{source_reason.lower()}" if source_reason in {"RuntimeError", "HTTPError", "ConnectionError", "Timeout"} else ""
            return {"status": "unavailable", "value": None, "reason": f"source_http_{response.status_code}{safe_suffix}"}
        if not isinstance(payload, dict):
            return {"status": "unavailable", "value": None, "reason": "source_invalid_payload"}
        period_value = float(payload.get("cleanRevenuePeriod", payload.get("cleanRevenue")))
        contractor_amount = float(payload.get("contractorAmount"))
        carryover_credit = float(payload.get("carryoverCredit") or 0)
        carryover_debit = float(payload.get("carryoverDebit") or 0)
        carryover_net = float(payload.get("carryoverNet") or 0)
        value = float(payload.get("cleanRevenueWithCarryover", period_value + carryover_net))
        if not payload.get("ok") or not all(math.isfinite(item) for item in (period_value, value, contractor_amount, carryover_credit, carryover_debit, carryover_net)):
            return {"status": "unavailable", "value": None, "reason": "source_invalid_payload"}
        raw_deal_revenue_rows = clean_revenue_deal_rows(payload)
        deal_revenue_rows = await enrich_clean_revenue_deal_rows(month, raw_deal_revenue_rows)
        payment_revenue_rows = await enrich_clean_revenue_deal_rows(month, clean_revenue_payment_rows(payload))
        returns_in_period = clean_revenue_returns(payload)
        contractor_cash_carryover = clean_revenue_contractor_cash_carryover(payload)
        carryover_rows = await enrich_carryover_commission_rows(
            month, clean_revenue_carryover_rows(payload),
        )
        commission_correction = round(sum(
            float(row["commission_correction"] or 0)
            for row in carryover_rows
            if row.get("commission_correction") is not None
        ), 2)
        try:
            returns_amount = float(payload.get("returnsAmount") or 0)
        except (TypeError, ValueError):
            returns_amount = 0.0
        if not math.isfinite(returns_amount) or returns_amount < 0:
            returns_amount = 0.0
        # The detailed ledger is the source used to split the total between
        # employees. Use the same confirmed-receipt sum in the headline card
        # whenever that ledger is available, so both views reconcile exactly.
        ledger_incoming = None
        if isinstance(payload.get("dealRevenueRows"), list):
            ledger_incoming = round(sum(
                row["bank_confirmed"] + row["manual_confirmed"]
                for row in raw_deal_revenue_rows
            ), 2)
        result = {
            "status": "online",
            "value": round(value, 2),
            "deal_basis_value": round(period_value, 2),
            "clean_revenue_period": round(period_value, 2),
            "carryover_credit": round(max(0.0, carryover_credit), 2),
            "carryover_debit": round(max(0.0, carryover_debit), 2),
            "carryover_net": round(carryover_net, 2),
            "carryover_rows": carryover_rows,
            "commission_correction": commission_correction,
            "contractor_amount": round(contractor_amount, 2),
            "contractor_bank_paid": None,
            "contractor_bank_transactions": [],
            # Recover gross receipts before the deal-based contractor reserve.
            "incoming_amount": ledger_incoming if ledger_incoming is not None else round(value + contractor_amount, 2),
            "returns_amount": round(returns_amount, 2),
            "returns_in_period": returns_in_period,
            "contractor_cash_carryover": contractor_cash_carryover,
            "calculation_version": str(payload.get("calculationVersion") or ""),
            "date_from": str(payload.get("dateFrom") or date_from),
            "date_to": str(payload.get("dateTo") or date_to),
            "generated_at": str(payload.get("generatedAt") or ""),
            "overdue_schedule_available": isinstance(payload.get("overdueScheduleRows"), list),
            "overdue_schedule_rows": clean_revenue_overdue_rows(payload),
            "deal_revenue_available": isinstance(payload.get("dealRevenueRows"), list),
            # Exact schedule-ledger net revenue, connected to the deal and
            # classified by the same rules as the sales dashboard.
            "deal_revenue_rows": deal_revenue_rows,
            "payment_revenue_available": isinstance(payload.get("paymentRevenueRows"), list),
            "payment_revenue_rows": payment_revenue_rows,
        }
        try:
            bank_paid = float(payload["contractorBankPaid"])
            if math.isfinite(bank_paid) and bank_paid >= 0:
                result["contractor_bank_paid"] = round(bank_paid, 2)
        except (KeyError, TypeError, ValueError):
            pass
        if isinstance(payload.get("contractorBankTransactions"), list):
            for tx in payload["contractorBankTransactions"]:
                if not isinstance(tx, dict):
                    continue
                try:
                    amount = float(tx.get("amount"))
                    if not math.isfinite(amount) or amount <= 0:
                        continue
                except (TypeError, ValueError):
                    continue
                result["contractor_bank_transactions"].append({
                    "date": str(tx.get("date") or ""),
                    "counterparty": str(tx.get("counterparty") or ""),
                    "amount": round(amount, 2),
                    "details": str(tx.get("details") or ""),
                })
        clean_revenue_cache[month] = result
        clean_revenue_cache_time[month] = time.monotonic()
        return result
    except httpx.TimeoutException:
        return {"status": "unavailable", "value": None, "reason": "source_timeout"}
    except httpx.HTTPError:
        return {"status": "unavailable", "value": None, "reason": "source_network_error"}
    except (TypeError, ValueError):
        return {"status": "unavailable", "value": None, "reason": "source_invalid_payload"}
    except Exception:
        previous = clean_revenue_cache.get(month)
        if previous:
            return {**previous, "status": "stale"}
        return {"status": "unavailable", "value": None, "reason": "source_unexpected_error"}


async def submit_actual_contractor_fact(payload: dict[str, Any]) -> dict[str, Any]:
    """Write a deal-linked contractor fact through the private payment ledger."""
    if not settings.clean_revenue_url or not settings.clean_revenue_token:
        raise HTTPException(503, "Интеграция «График платежей» не настроена")
    target = urlparse(settings.clean_revenue_url)
    if target.scheme != "https" or not target.netloc:
        raise HTTPException(503, "Некорректный адрес интеграции «График платежей»")
    endpoint = target._replace(
        path="/api/operations/actual-contractor", params="", query="", fragment="",
    ).geturl()
    try:
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=False) as session:
            response = await session.post(
                endpoint,
                json=payload,
                headers={"Authorization": f"Bearer {settings.clean_revenue_token}", "Accept": "application/json"},
            )
        result = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "Не удалось связаться с «Графиком платежей»") from exc
    if response.status_code >= 400 or not isinstance(result, dict) or not result.get("ok"):
        message = result.get("error") if isinstance(result, dict) else "Факт подрядчика не сохранён"
        raise HTTPException(response.status_code if response.status_code >= 400 else 502, str(message))
    # The next snapshot must read the newly persisted immutable event instead
    # of keeping the old monthly financial cache for another minute.
    clean_revenue_cache.clear()
    clean_revenue_cache_time.clear()
    return result


async def load_clean_revenue_through(month: str, report_date: datetime) -> dict:
    """Read clean revenue accumulated from the first of month through report_date."""
    date_from, month_end = clean_revenue_period(month)
    date_to = report_date.date().isoformat()
    if not date_from or not (date_from <= date_to <= month_end):
        return {"status": "unavailable", "value": None, "reason": "invalid_period"}
    if date_to == month_end:
        return await load_clean_revenue(month)
    if not settings.clean_revenue_url or not settings.clean_revenue_token:
        return {"status": "not_configured", "value": None}
    target = urlparse(settings.clean_revenue_url)
    if target.scheme != "https" or not target.netloc:
        return {"status": "invalid_configuration", "value": None}
    try:
        async with httpx.AsyncClient(timeout=75.0, follow_redirects=False) as session:
            response = await session.get(
                settings.clean_revenue_url,
                params={"date_from": date_from, "date_to": date_to, "include_overdue": "0"},
                headers={"Authorization": f"Bearer {settings.clean_revenue_token}", "Accept": "application/json"},
            )
        payload = response.json()
        value = float(payload.get("cleanRevenue")) if isinstance(payload, dict) else float("nan")
        if response.status_code != 200 or not payload.get("ok") or not math.isfinite(value):
            return {"status": "unavailable", "value": None, "reason": "source_invalid_payload"}
        return {
            "status": "online",
            "value": round(value, 2),
            "date_from": str(payload.get("dateFrom") or date_from),
            "date_to": str(payload.get("dateTo") or date_to),
        }
    except (httpx.HTTPError, TypeError, ValueError):
        return {"status": "unavailable", "value": None, "reason": "source_unavailable"}


async def load_clean_revenue_day(selected_date: str) -> dict:
    """Return receipts and net revenue for one calendar day from the ledger."""
    try:
        parsed = datetime.strptime(selected_date, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return {"status": "unavailable", "value": None, "reason": "invalid_period"}
    if not settings.clean_revenue_url or not settings.clean_revenue_token:
        return {"status": "not_configured", "value": None}
    target = urlparse(settings.clean_revenue_url)
    if target.scheme != "https" or not target.netloc:
        return {"status": "invalid_configuration", "value": None}
    day = parsed.isoformat()
    try:
        async with httpx.AsyncClient(timeout=75.0, follow_redirects=False) as session:
            response = await session.get(
                settings.clean_revenue_url,
                params={"date_from": day, "date_to": day, "include_overdue": "0"},
                headers={"Authorization": f"Bearer {settings.clean_revenue_token}", "Accept": "application/json"},
            )
        payload = response.json()
        value = float(payload.get("cleanRevenue")) if isinstance(payload, dict) else float("nan")
        contractor_amount = float(payload.get("contractorAmount")) if isinstance(payload, dict) else float("nan")
        if (
            response.status_code != 200
            or not payload.get("ok")
            or not math.isfinite(value)
            or not math.isfinite(contractor_amount)
        ):
            return {"status": "unavailable", "value": None, "reason": "source_invalid_payload"}
        return {
            "status": "online",
            "value": round(value, 2),
            "contractor_amount": round(contractor_amount, 2),
            # "Поступления" in the dashboard is the confirmed total before
            # the contractor reserve: net revenue plus that reserve.
            "incoming_amount": round(value + contractor_amount, 2),
            "date_from": str(payload.get("dateFrom") or day),
            "date_to": str(payload.get("dateTo") or day),
        }
    except (httpx.HTTPError, TypeError, ValueError):
        return {"status": "unavailable", "value": None, "reason": "source_unavailable"}


def _clean_revenue_storage_key(month: str) -> str:
    return f"clean_revenue_cache:{month}"


def _sales_plan_amount(month: str) -> float | None:
    """Return the configured monthly sales plan without turning a bad plan into zero."""
    try:
        value = (storage.plan_dict(month).get("sales|overall|") or {}).get("sales_amount")
        number = float(value)
    except (AttributeError, TypeError, ValueError):
        return None
    return round(number, 2) if math.isfinite(number) else None


def cached_clean_revenue(month: str) -> dict:
    """Return the last validated finance result without blocking a request."""
    cached = clean_revenue_cache.get(month)
    if isinstance(cached, dict) and cached.get("status") in {"online", "stale"}:
        return dict(cached)
    return {"status": "updating", "value": None, "contractor_amount": None}


def schedule_clean_revenue_refresh(month: str):
    """Refresh finance once in background; never make an API response wait."""
    task = clean_revenue_tasks.get(month)
    if task and not task.done():
        return task
    cached_at = clean_revenue_cache_time.get(month, 0)
    if clean_revenue_cache.get(month) and time.monotonic() - cached_at < CLEAN_REVENUE_REFRESH_SECONDS:
        return None
    failure = clean_revenue_failures.get(month)
    if failure and time.monotonic() - failure["at"] < CLEAN_REVENUE_FAILURE_COOLDOWN_SECONDS:
        return None

    async def runner():
        try:
            # Storage uses a synchronous Supabase client. Hydrate it away from
            # the event loop, then keep serving that last confirmed value while
            # the financial source recalculates in the background.
            if month not in clean_revenue_cache:
                saved = await asyncio.to_thread(storage.get_setting, _clean_revenue_storage_key(month), {})
                if (
                    isinstance(saved, dict)
                    and saved.get("status") == "online"
                    and saved.get("calculation_version") == CLEAN_REVENUE_CALCULATION_VERSION
                ):
                    clean_revenue_cache[month] = {
                        **{key: value for key, value in saved.items() if key != "saved_at"},
                        "cached_snapshot": True,
                    }
                    clean_revenue_cache_time[month] = 0
                    await broadcast({"type": "refresh", "month": month})
            result = await load_clean_revenue(month)
            if isinstance(result, dict) and result.get("status") == "online":
                clean_revenue_cache[month] = result
                clean_revenue_cache_time[month] = time.monotonic()
                clean_revenue_failures.pop(month, None)
                await asyncio.to_thread(storage.set_setting, _clean_revenue_storage_key(month), {
                    **result, "saved_at": datetime.now(ZoneInfo(settings.timezone)).isoformat(),
                })
                await broadcast({"type": "refresh", "month": month})
            else:
                clean_revenue_failures[month] = {
                    "at": time.monotonic(),
                    "reason": str((result or {}).get("reason") or "source_unavailable"),
                }
                previous = clean_revenue_cache.get(month)
                if isinstance(previous, dict) and previous.get("value") is not None:
                    clean_revenue_cache[month] = {
                        **previous,
                        "status": "stale",
                        "last_attempt": datetime.now(ZoneInfo(settings.timezone)).isoformat(),
                    }
                    await broadcast({"type": "refresh", "month": month})
        finally:
            clean_revenue_tasks.pop(month, None)

    task = asyncio.create_task(runner())
    clean_revenue_tasks[month] = task
    return task


async def load_jarvis_operations(resource: str, params: dict[str, str] | None = None):
    """Proxy a bounded read-only Jarvis payload so its token never reaches the browser."""
    allowed = {"sales-calls", "personal-calls", "crm-audit", "marketing", "reactivation-recommendations"}
    if resource not in allowed:
        return {"ok": False, "status": "invalid_resource"}
    if not settings.jarvis_operations_url or not settings.jarvis_operations_token:
        return {"ok": False, "status": "not_configured"}
    target = urlparse(settings.jarvis_operations_url)
    if target.scheme != "https" or not target.netloc:
        return {"ok": False, "status": "invalid_configuration"}
    cache_key = resource + ":" + json.dumps(params or {}, sort_keys=True)
    cached = jarvis_operations_cache.get(cache_key)
    if cached and time.monotonic() - jarvis_operations_cache_time.get(cache_key, 0) < 60:
        return cached
    try:
        url = settings.jarvis_operations_url.rstrip("/") + f"/api/integrations/operations/{resource}"
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as session:
            async with session.stream(
                "GET", url, params=params or {}, headers={"Authorization": f"Bearer {settings.jarvis_operations_token}", "Accept": "application/json"}
            ) as response:
                if response.status_code != 200:
                    raise ValueError(f"upstream_http_{response.status_code}")
                if int(response.headers.get("Content-Length") or 0) > 2 * 1024 * 1024:
                    raise ValueError("response_too_large")
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 2 * 1024 * 1024:
                        raise ValueError("Jarvis response too large")
        payload = json.loads(raw)
        if not isinstance(payload, dict) or not payload.get("ok"):
            raise ValueError("invalid Jarvis payload")
        result = {"ok": True, "status": "online", "data": payload}
        jarvis_operations_cache[cache_key] = result
        jarvis_operations_cache_time[cache_key] = time.monotonic()
        return result
    except Exception as exc:
        logger.warning("Jarvis operations %s unavailable: %s", resource, exc)
        previous = jarvis_operations_cache.get(cache_key)
        if previous:
            return {**previous, "status": "stale"}
        return {"ok": False, "status": "unavailable", "reason": str(exc)}


async def reactivate_jarvis_deal(deal_id: str):
    """Forward one confirmed action to Jarvis without exposing its token."""
    if not deal_id.isdigit():
        raise HTTPException(400, "Некорректный ID сделки")
    if not settings.jarvis_operations_url or not settings.jarvis_operations_token:
        raise HTTPException(503, "Интеграция Jarvis не настроена")
    target = urlparse(settings.jarvis_operations_url)
    if target.scheme != "https" or not target.netloc:
        raise HTTPException(503, "Некорректная настройка Jarvis")
    url = (
        settings.jarvis_operations_url.rstrip("/")
        + f"/api/integrations/operations/reactivation-recommendations/{deal_id}/reactivate"
    )
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as session:
            response = await session.post(
                url,
                headers={"Authorization": f"Bearer {settings.jarvis_operations_token}", "Accept": "application/json"},
                json={"actor": "dashboard-full-access"},
            )
        payload = response.json()
    except Exception as exc:
        raise HTTPException(503, "Jarvis временно недоступен") from exc
    if response.status_code != 200 or not isinstance(payload, dict) or not payload.get("ok"):
        message = payload.get("error") if isinstance(payload, dict) else "Перенос не подтверждён Jarvis"
        raise HTTPException(409, str(message or "Перенос не подтверждён Jarvis"))
    jarvis_operations_cache.pop("reactivation-recommendations:{}", None)
    jarvis_operations_cache_time.pop("reactivation-recommendations:{}", None)
    return payload


async def _recent_call_activities(owner_type_id: int, owner_ids: list[str], since: datetime):
    """Return recent call activities for a bounded set of CRM owners.

    Activity history can be much larger than the sales funnel.  Querying only
    active sales deals and their companies keeps the assistant's read-only
    context small while still answering the manager's follow-up question.
    """
    unique_ids = list(dict.fromkeys(str(value) for value in owner_ids if str(value).strip()))
    if not unique_ids:
        return []
    fields = ["ID", "OWNER_ID", "OWNER_TYPE_ID", "TYPE_ID", "CREATED", "LAST_UPDATED", "COMPLETED"]

    async def load_chunk(chunk):
        return await client.list_all("crm.activity.list", {
            "order": {"CREATED": "DESC", "ID": "DESC"},
            "filter": {
                "TYPE_ID": 2,
                "OWNER_TYPE_ID": owner_type_id,
                "OWNER_ID": chunk,
                "COMPLETED": "Y",
                ">=CREATED": since.isoformat(),
            },
            "select": fields,
        }) or []

    rows = await asyncio.gather(*(load_chunk(unique_ids[offset:offset + 50]) for offset in range(0, len(unique_ids), 50)))
    return [row for group in rows for row in group if isinstance(row, dict)]


async def load_sales_communication_gaps(now: datetime | None = None):
    """Build an exact, compact answer to "which active companies were not called".

    A company is in the gap list only when it has an open deal in the sales
    funnel and neither that deal nor the company itself has a CRM call activity
    during the last 14 days.  The check intentionally uses live CRM activities,
    rather than the dashboard's sales snapshot or the one-day Jarvis feed.
    """
    now = now or datetime.now(ZoneInfo(settings.timezone))
    cache_key = now.date().isoformat()
    cached = communication_gap_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < COMMUNICATION_GAP_REFRESH_SECONDS:
        return copy.deepcopy(cached[1])

    since = now - timedelta(days=COMMUNICATION_GAP_DAYS)
    try:
        deals = await client.deal_list({"CATEGORY_ID": 0, "CLOSED": "N"}, [
            "ID", "TITLE", "COMPANY_ID", "ASSIGNED_BY_ID", "STAGE_ID",
        ]) or []
        company_deals = {}
        without_company = 0
        for deal in deals:
            company_id = str(deal.get("COMPANY_ID") or "").strip()
            if not company_id:
                without_company += 1
                continue
            company_deals.setdefault(company_id, []).append(deal)

        company_ids = list(company_deals)
        company_rows = []
        for offset in range(0, len(company_ids), 50):
            company_rows.extend(await client.list_all("crm.company.list", {
                "order": {"ID": "ASC"},
                "filter": {"@ID": company_ids[offset:offset + 50]},
                "select": ["ID", "TITLE"],
            }) or [])
        company_names = {
            str(row.get("ID") or ""): str(row.get("TITLE") or f"Компания {row.get('ID')}")
            for row in company_rows if isinstance(row, dict) and row.get("ID")
        }

        deal_calls, company_calls, meta = await asyncio.gather(
            _recent_call_activities(2, [str(deal.get("ID") or "") for deal in deals], since),
            _recent_call_activities(4, company_ids, since),
            client.meta(),
        )
        recent_company_ids = set()
        deal_company = {
            str(deal.get("ID") or ""): company_id
            for company_id, rows in company_deals.items() for deal in rows
        }
        for activity in deal_calls:
            company_id = deal_company.get(str(activity.get("OWNER_ID") or ""))
            if company_id:
                recent_company_ids.add(company_id)
        for activity in company_calls:
            company_id = str(activity.get("OWNER_ID") or "")
            if company_id in company_deals:
                recent_company_ids.add(company_id)

        gaps = []
        stage_labels = (meta.get("status_by_entity") or {}).get("DEAL_STAGE") or {}
        for company_id, rows in company_deals.items():
            if company_id in recent_company_ids:
                continue
            primary = rows[0]
            manager_id = primary.get("ASSIGNED_BY_ID")
            gaps.append({
                "company_id": company_id,
                "company": company_names.get(company_id) or f"Компания {company_id}",
                "active_deals": len(rows),
                "deal_id": str(primary.get("ID") or ""),
                "deal_title": str(primary.get("TITLE") or ""),
                "manager": user_name(meta, manager_id),
                "stage": stage_labels.get(str(primary.get("STAGE_ID") or "")) or str(primary.get("STAGE_ID") or ""),
                "url": f"{client.portal}/crm/deal/details/{primary.get('ID')}/" if primary.get("ID") else "",
            })
        gaps.sort(key=lambda row: (row["manager"], row["company"].casefold(), row["company_id"]))
        result = {
            "status": "online",
            "checked_at": now.isoformat(),
            "days_without_call": COMMUNICATION_GAP_DAYS,
            "active_companies": len(company_deals),
            "active_deals_without_company": without_company,
            "companies_without_call_count": len(gaps),
            "companies_without_call": gaps[:80],
            "scope_note": (
                "Проверены только компании с активными сделками отдела продаж. "
                "Компания попадает в список, если в CRM нет завершённого звонка (активность TYPE_ID=2) "
                "по её активной сделке или по самой компании за последние 14 дней."
            ),
        }
    except Exception:
        result = {
            "status": "unavailable",
            "days_without_call": COMMUNICATION_GAP_DAYS,
            "scope_note": "История звонков CRM временно недоступна; число компаний не рассчитано.",
        }
    communication_gap_cache[cache_key] = (time.monotonic(), copy.deepcopy(result))
    return result


SNAPSHOT_SCHEMA_VERSION = "sales-tail-v3"


def persistent_snapshot_key(month: str, period: str, custom_start: str = "", custom_end: str = ""):
    return "|".join([SNAPSHOT_SCHEMA_VERSION,month,period,custom_start or "",custom_end or ""])


async def warm_snapshot_from_storage(month: str, period: str, custom_start: str = "", custom_end: str = ""):
    key=(month,period,custom_start or "",custom_end or "")
    if key in cache and key in detail_cache:return True
    pkey=persistent_snapshot_key(month,period,custom_start,custom_end)
    try:
        saved, saved_details = await asyncio.gather(
            asyncio.to_thread(storage.snapshot_cache,pkey),
            asyncio.to_thread(storage.detail_snapshot_cache,pkey),
        )
    except Exception:
        return False
    snap=(saved or {}).get("snapshot") if isinstance(saved,dict) else None
    details=(saved_details or {}).get("details") if isinstance(saved_details,dict) else None
    if not isinstance(snap,dict) or not snap.get("ok"):return False
    cache[key]=snap
    cache_time[key]=0
    detail_cache[key]=details if isinstance(details,dict) else {}
    return True

async def warm_details_from_storage(month: str, period: str, custom_start: str = "", custom_end: str = ""):
    key=(month,period,custom_start or "",custom_end or "")
    existing=detail_cache.get(key)
    if isinstance(existing,dict) and existing:
        return True
    pkey=persistent_snapshot_key(month,period,custom_start,custom_end)
    try:
        saved=await asyncio.to_thread(storage.detail_snapshot_cache,pkey)
    except Exception:
        return False
    details=(saved or {}).get("details") if isinstance(saved,dict) else None
    if not isinstance(details,dict) or not details:
        return False
    detail_cache[key]=details
    return True


async def derive_snapshot_from_month_cache(month: str, period: str, custom_start: str = "", custom_end: str = ""):
    """Populate an in-month range from the ready monthly snapshot.

    A custom period needs no new Bitrix request: sales are monthly by
    definition and the production reducer works from the persisted monthly
    detail rows.  Returning ``False`` preserves the existing full-sync path
    for a missing base snapshot or for cross-month dates.
    """
    if period == "month":
        return False
    key = (month, period, custom_start or "", custom_end or "")
    base_key = (month, "month", "", "")
    if base_key not in cache and not await warm_snapshot_from_storage(month, "month"):
        return False
    base_snapshot = cache.get(base_key)
    base_details = detail_cache.get(base_key)
    production_details = base_details.get("production") if isinstance(base_details, dict) else None
    # A legacy KPI-only snapshot cannot be safely reduced to a calendar range.
    # Fall through to a normal background sync rather than inventing zeroes.
    if not isinstance(base_snapshot, dict) or not isinstance(production_details, dict) or not production_details:
        return False
    derived = derive_production_period(
        month, period, settings.timezone,
        base_snapshot.get("production") or {},
        production_details,
        custom_start, custom_end,
    )
    if derived is None:
        return False
    production, production_details = derived
    period_start, period_end, _ = period_bounds(month, period, settings.timezone, custom_start, custom_end)
    # Sales are monthly and immutable here; keep their large drill-down tree by
    # reference instead of cloning it for every calendar click.
    snapshot = {**base_snapshot, **{
        "period": period,
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "production": production,
        "sync_seconds": 0.0,
        "derived_from_month_snapshot": True,
    }}
    details = {**base_details, "production": production_details}
    cache[key] = snapshot
    detail_cache[key] = details
    cache_time[key] = cache_time.get(base_key, time.monotonic())
    derived_range_cache_time[key] = time.monotonic()
    _trim_derived_range_cache()
    return True


def _trim_derived_range_cache():
    while len(derived_range_cache_time) > DERIVED_RANGE_CACHE_LIMIT:
        oldest = min(derived_range_cache_time, key=derived_range_cache_time.get)
        derived_range_cache_time.pop(oldest, None)
        cache.pop(oldest, None)
        detail_cache.pop(oldest, None)
        cache_time.pop(oldest, None)


def invalidate_derived_ranges(month: str):
    for key in list(derived_range_cache_time):
        if key[0] == month:
            derived_range_cache_time.pop(key, None)
            cache.pop(key, None)
            detail_cache.pop(key, None)
            cache_time.pop(key, None)


FULL_ACCESS = "full"
MARKETER_ACCESS = "marketer"
ACCESS_COOKIE = "mavis_access"


def auth_hash():
    """Backward-compatible value for existing owner sessions."""
    return hashlib.sha256((settings.view_password or "").encode()).hexdigest()


def access_control_enabled():
    return bool(settings.view_password or settings.marketer_password)


def session_token(role: str):
    if role not in {FULL_ACCESS, MARKETER_ACCESS} or not settings.dashboard_session_secret:
        return ""
    signature = hmac.new(
        settings.dashboard_session_secret.encode("utf-8"),
        f"mavis-dashboard:{role}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{role}.{signature}"


def request_access_role(request: Request):
    if not access_control_enabled():
        return FULL_ACCESS
    token = str(request.cookies.get(ACCESS_COOKIE) or "")
    for role in (FULL_ACCESS, MARKETER_ACCESS):
        expected = session_token(role)
        if expected and secrets.compare_digest(token, expected):
            return role
    # Existing owner sessions keep working when marketer access is enabled.
    if settings.view_password and secrets.compare_digest(
        str(request.cookies.get("mavis_view") or ""), auth_hash()
    ):
        return FULL_ACCESS
    return ""


def bitrix_local_app_ready() -> bool:
    return bool(
        portal_host(settings.bitrix_portal_domain)
        and settings.bitrix_local_session_secret
    )


def bitrix_local_token_key(portal: str) -> str:
    return f"bitrix_local_application_token:{portal_host(portal)}"


def stored_bitrix_application_fingerprint(portal: str) -> str:
    return str(storage.get_setting(bitrix_local_token_key(portal), "") or "")


def verified_bitrix_application_token(portal: str, token: str) -> bool:
    """Accept an optional env override or the one-way reference created on install."""
    try:
        supplied = application_token_fingerprint(token, secret=settings.bitrix_local_session_secret)
    except ValueError:
        return False
    if settings.bitrix_local_application_token:
        expected = application_token_fingerprint(settings.bitrix_local_application_token, secret=settings.bitrix_local_session_secret)
    else:
        expected = stored_bitrix_application_fingerprint(portal)
    return bool(expected and secrets.compare_digest(supplied, expected))


def request_bitrix_identity(request: Request) -> BitrixIdentity | None:
    """Read only a server-signed identity; browser values never define a user."""
    if not bitrix_local_app_ready():
        return None
    identity = read_session(
        request.cookies.get(BITRIX_SESSION_COOKIE, ""),
        secret=settings.bitrix_local_session_secret,
    )
    if not identity or identity.portal != portal_host(settings.bitrix_portal_domain):
        return None
    return identity


def require_bitrix_identity(request: Request) -> BitrixIdentity:
    identity = request_bitrix_identity(request)
    if not identity:
        raise HTTPException(401, "Откройте личный кабинет из Bitrix24")
    return identity


async def verify_bitrix_launch(domain: str, launch_token: str) -> tuple[str, str]:
    """Verify the Bitrix frame token server-side without persisting it."""
    expected_domain = portal_host(settings.bitrix_portal_domain)
    actual_domain = portal_host(domain)
    if not expected_domain or actual_domain != expected_domain:
        raise HTTPException(403, "Запуск разрешён только из настроенного портала Bitrix24")
    if not launch_token or len(launch_token) > 10_000:
        raise HTTPException(401, "Bitrix24 не передал токен запуска")
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as session:
            response = await session.post(
                f"https://{actual_domain}/rest/user.current.json",
                data={"auth": launch_token},
            )
        payload = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        user = payload.get("result") if isinstance(payload, dict) else None
        user_id = str((user or {}).get("ID") or "")
        if response.status_code != 200 or not user_id.isdigit():
            raise HTTPException(401, "Bitrix24 не подтвердил пользователя")
        return actual_domain, user_id
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError, TypeError):
        raise HTTPException(503, "Не удалось проверить вход в Bitrix24") from None


def is_marketer(request: Request):
    return getattr(request.state, "dashboard_access", "") == MARKETER_ACCESS


def require_full_access(request: Request):
    if is_marketer(request):
        raise HTTPException(403, "Доступ к операционным данным закрыт для роли «Маркетолог»")


def anonymize_for_marketer(value):
    """Preserve dashboard shape while removing all non-marketing payload values."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return None
    if isinstance(value, str):
        return ""
    if isinstance(value, list):
        return [anonymize_for_marketer(item) for item in value]
    if isinstance(value, dict):
        return {key: anonymize_for_marketer(item) for key, item in value.items()}
    return None


def marketer_snapshot(snapshot):
    """Keep navigation metadata, redact every non-marketing dashboard datum."""
    metadata = {
        key: snapshot.get(key)
        for key in (
            "ok", "month_key", "period", "period_label", "generatedAt",
            "generated_at", "updated_at", "syncing", "cached_snapshot", "derived_from_month_snapshot",
        )
        if key in snapshot
    }
    redacted = {
        key: anonymize_for_marketer(value)
        for key, value in snapshot.items()
        if key not in metadata
    }
    return {
        **redacted,
        **metadata,
        "access": {"role": MARKETER_ACCESS, "masked": True},
    }


def is_public_path(path: str):
    return path in {"/login", "/logout", "/health", "/manifest.webmanifest", "/service-worker.js", "/bitrix/install", "/bitrix/launch", "/cabinet", "/cabinet-legacy", "/cabinet/production-date", "/api/cabinet/me", "/api/cabinet/managers", "/api/cabinet/workday", "/api/cabinet/calls", "/api/cabinet/listening", "/api/cabinet/salary", "/api/cabinet/activity-action", "/api/cabinet/iso-suot/gaps", "/api/cabinet/production-date/deal", "/api/cabinet/production-date/confirm", "/api/bitrix/event", "/api/reports/test-send", "/api/reports/capture-preview", "/api/reports/schedule"} or path.startswith("/api/cabinet/calls/") or path.startswith("/api/reports/capture-preview/") or path.startswith("/api/cabinet/payroll") or path.startswith("/static/")


def marketer_allowed_path(path: str):
    return path in {"/", "/api/snapshot", "/api/marketing", "/events"}

def _default_dormant_stages(available):
    if not available:return []
    out=[]
    for s in available:
        n=str(s).strip().lower()
        if 'черн' in n: continue
        if 'в производство' in n: continue
        if 'возврат' in n and 'потенциаль' not in n: continue
        out.append(s)
    return out

def _dormant_stages(available):
    eligible = _default_dormant_stages(available)
    eligible_set = set(eligible)
    raw=storage.get_setting('dormant_stages','').strip()
    if raw:
        try:
            vals=json.loads(raw)
            if isinstance(vals,list):
                cleaned=[v for v in vals if v in eligible_set]
                if cleaned:
                    return cleaned
        except:
            pass
    return eligible


def _capture_dormant_baseline(month, details, observed_at=None):
    """Persist the first-day stuck-deal cohort without overwriting it later."""
    existing = storage.dormant_baseline(month)
    if existing:
        return existing
    if month == "2026-09":
        storage.set_dormant_baseline(month, SEPTEMBER_2026_DORMANT_BASELINE)
        return SEPTEMBER_2026_DORMANT_BASELINE
    observed_at = observed_at or datetime.now(ZoneInfo(settings.timezone))
    if month != observed_at.strftime("%Y-%m") or observed_at.day != 1:
        return {}
    rows = ((details or {}).get("production") or {}).get("dormant") or []
    baseline = {
        "baseline_date": observed_at.date().isoformat(),
        "count": len(rows),
        "ids": sorted({str(row.get("id")) for row in rows if row.get("id")}),
        "source": "automatic_first_day",
    }
    storage.set_dormant_baseline(month, baseline)
    return baseline


def _stuck_flow(month, details, observed_at=None):
    observed_at = observed_at or datetime.now(ZoneInfo(settings.timezone))
    baseline = storage.dormant_baseline(month)
    prod = (details or {}).get("production") or {}
    current_rows = list(prod.get("dormant") or [])
    baseline_ids = {str(value) for value in (baseline.get("ids") or [])}

    def only_baseline(rows):
        # September's original list is unavailable, so its confirmed totals use
        # all completions from the first day. Future cohorts are exact by ID.
        rows = list(rows or [])
        return [row for row in rows if str(row.get("id")) in baseline_ids] if baseline_ids else rows

    def delta(value, start):
        change = int(value) - int(start)
        return {"value": change, "pct": round(change / start * 100, 1) if start else None}

    current_count = len(current_rows)
    to_returns = only_baseline(prod.get("dormant_to_return"))
    to_production = only_baseline(prod.get("dormant_to_production"))
    base_count = int(baseline.get("count") or 0)
    confirmed_returns = baseline.get("confirmed_to_return_count")
    confirmed_production = baseline.get("confirmed_to_production_count")

    def confirmed_total(confirmed, rows):
        """Extend a manually reconciled total without recounting its history.

        September's first-day cohort was unavailable, so its first transition
        totals were confirmed by hand.  The confirmation has an explicit
        cut-off: subsequent Bitrix history rows are new work and must increase
        the tile, while older rows would only duplicate the hand count.
        """
        if confirmed is None:
            return len(rows)
        cutoff = parse_dt(baseline.get("confirmed_through"), observed_at.tzinfo)
        if not cutoff:
            return int(confirmed)
        additions = [
            row for row in rows
            if (completed_at := parse_dt(row.get("completion_at"), observed_at.tzinfo))
            and completed_at > cutoff
        ]
        return int(confirmed) + len(additions)
    # The September cohort was reconciled manually because its first-day list
    # is no longer available.  Preserve that confirmed result and add only
    # transitions made after the reconciliation date.
    returns_count = confirmed_total(confirmed_returns, to_returns)
    production_count = confirmed_total(confirmed_production, to_production)
    return {
        "available": bool(baseline),
        "baseline_date": baseline.get("baseline_date") or f"{month}-01",
        "as_of": observed_at.date().isoformat(),
        "baseline_count": base_count,
        "current_count": current_count,
        "to_returns_count": returns_count,
        "to_production_count": production_count,
        "current_delta": delta(current_count, base_count),
        "returns_delta": delta(returns_count, 0),
        "production_delta": delta(production_count, 0),
        "exact_cohort": bool(baseline_ids),
    }

def _stuck_breakdown(month, details, flow):
    prod = (details or {}).get("production") or {}
    baseline = storage.dormant_baseline(month)
    ids = {str(value) for value in baseline.get("ids") or []}
    def unique(rows):
        return list({str(row.get("id")): row for row in rows if row.get("id")}.values())
    current = unique(prod.get("dormant") or [])
    def transitions(key):
        rows = unique(prod.get(key) or [])
        return [row for row in rows if not ids or str(row.get("id")) in ids]
    to_prod = transitions("dormant_to_production")
    to_return = transitions("dormant_to_return")
    # Manually reconciled historical totals have no reliable group attribution.
    legacy = baseline.get("confirmed_to_return_count") is not None or baseline.get("confirmed_to_production_count") is not None
    def reasons(rows, key="stuck_reasons"):
        acc = {}
        for row in rows:
            values = row.get(key) or ["Причина не указана"]
            if not isinstance(values, list): values = [values]
            names = set()
            for value in values:
                label = str(value).strip()
                if not label: continue
                if label.isupper(): label = label[:1] + label[1:].lower()
                names.add(label)
            for label in names or {"Причина не указана"}:
                item = acc.setdefault(label, {"name": label, "count": 0, "amount": 0, "ids": []})
                item["ids"].append(str(row.get("id")))
                item["count"] += 1
                item["amount"] += float(row.get("amount") or 0)
        return sorted(acc.values(), key=lambda item: (-item["count"], item["name"]))
    def totals(rows):
        return {"count": len(rows), "amount": round(sum(float(r.get("amount") or 0) for r in rows), 2), "companies": len({r.get("company_id") for r in rows if r.get("company_id")}), "reasons": reasons(rows), "ids": [str(r["id"]) for r in rows if r.get("id")]}
    def group(name):
        rows = [r for r in current if name == "all" or dormant_group(r.get("stage")) == name]
        a = [r for r in to_prod if name == "all" or dormant_group(r.get("source_stage")) == name]
        b = [r for r in to_return if name == "all" or dormant_group(r.get("source_stage")) == name]
        result = totals(rows)
        result.update(to_production=totals(a), to_return=totals(b))
        result["to_return"]["reasons"] = reasons(b, "return_reason")
        if legacy:
            result["to_production"]["count"] = flow["to_production_count"] if name == "all" else None
            result["to_return"]["count"] = flow["to_returns_count"] if name == "all" else None
        result["stages"] = [{"name": stage, **totals([r for r in rows if r.get("stage") == stage])} for stage in sorted({r.get("stage") or "Не указана" for r in rows})]
        return result
    potential = [r for r in current if str(r.get("stage") or "").strip().lower() == "потенциальный возврат"]
    return {**{name: group(name) for name in ("all", "active", "inactive", "unknown")},
            "deals": {str(r["id"]): {k: r.get(k) for k in ("id", "title", "company", "service", "expert", "amount", "url", "stage")} for r in current + to_prod + to_return if r.get("id")},
            "legacy": legacy, "potential": [{k: r.get(k) for k in ("id", "title", "company", "service", "expert", "amount", "url", "stuck_reasons", "potential_return_comment", "potential_return_comment_available")} for r in potential]}


def _apply_runtime(snap, details, month, compact=False):
    if compact:
        # The hub only needs a handful of sales metrics.  Copy just the path
        # that receives the finance overlay and keep drill-down arrays shared.
        sales_source = snap.get("sales") or {}
        sales = dict(sales_source)
        overall = dict(sales.get("overall") or {})
        total = dict(overall.get("total") or {})
        total["metrics"] = dict(total.get("metrics") or {})
        overall["total"] = total
        sales["overall"] = overall
        x = {**snap, "sales": sales, "production": copy.deepcopy(snap.get("production") or {})}
    else:
        x=copy.deepcopy(snap)
    x['plans']=storage.plan_dict(month)
    # The roster remains global; only visibility is scoped to this report month.
    # Keeping both values lets the UI hide someone without deleting history.
    x['team_roster']=storage.team()
    x['hidden_team']=storage.hidden_team(month)
    x['team']=storage.team_for_month(month)
    x['comments']=storage.comments(month)
    x['manual_nps']=storage.manual_nps(month)
    x['storage_backend']=storage.backend_name
    traffic_assignments=storage.get_setting('sales_source_overrides',{})
    if not isinstance(traffic_assignments,dict): traffic_assignments={}
    x['traffic_config']={
        'assignments':traffic_assignments,
        'groups':['Холодные продажи','Входящий трафик продажи','Повторные продажи по базе','Прочее'],
        'available_sources':(x.get('sales') or {}).get('available_sources') or []
    }
    available=x.get('available_dormant_stages') or []
    selected=_dormant_stages(available)
    x['dormant_config']={'selected_stages':selected,'available_stages':available}
    prod_details=(details or {}).get('production') or {}
    p=x.get('production',{});k=p.get('kpi',{})
    # Old persisted snapshots predate the weekly production block. Rebuild it
    # from their detail rows so a redeploy does not show an empty weekly view.
    month_start=month_bounds(month,settings.timezone)[0]
    for row in prod_details.get('closed') or []:
        row.setdefault('close_week',week_of_month(parse_dt(row.get('close'),month_start.tzinfo),month_start))
    p['weekly']=production_weekly_dynamics(list(prod_details.get('closed') or []),month_start)
    all_rows=list(prod_details.get('dormant') or [])
    p['stuck_flow'] = _stuck_flow(month, details)
    # The browser requests compact snapshots; production breakdown must be included.
    p['stuck_breakdown'] = _stuck_breakdown(month, details, p['stuck_flow'])
    # Управленческий показатель «Зависшие» считается только из карточек,
    # чья предполагаемая дата закрытия попадает в выбранный период.
    expected_rows=list(prod_details.get('dormant_expected') or [])
    rows=[r for r in expected_rows if not selected or r.get('stage') in selected]
    k['dormant_all_count']=len(all_rows);k['dormant_all_amount']=round(sum(float(r.get('amount') or 0) for r in all_rows),2)
    k['dormant_count']=len(rows);k['dormant_amount']=round(sum(float(r.get('amount') or 0) for r in rows),2)
    k['dormant_expected_count']=len(rows)
    all_with_reason=[r for r in all_rows if r.get('stuck_reasons')]
    with_reason=[r for r in rows if r.get('stuck_reasons')]
    without_reason=[r for r in rows if not r.get('stuck_reasons')]
    k['dormant_all_with_reason_count']=len(all_with_reason)
    k['dormant_all_with_reason_amount']=round(sum(float(r.get('amount') or 0) for r in all_with_reason),2)
    k['dormant_with_reason_count']=len(with_reason)
    k['dormant_with_reason_amount']=round(sum(float(r.get('amount') or 0) for r in with_reason),2)
    k['dormant_with_reason_pct']=round(len(with_reason)/len(rows)*100,1) if rows else 0
    k['dormant_without_reason_count']=len(without_reason)
    active_rows=list(prod_details.get('active') or [])
    month_end=month_bounds(month,settings.timezone)[1]
    active_with_reason=[r for r in active_rows if r.get('stuck_reasons')]
    active_expected_month=[r for r in active_rows if (value:=parse_dt(r.get('expected_close'),month_start.tzinfo)) and month_start<=value<month_end]
    active_with_reason_expected_month=[r for r in active_with_reason if (value:=parse_dt(r.get('expected_close'),month_start.tzinfo)) and month_start<=value<month_end]
    k['active_stuck_with_reason_count']=len(active_with_reason)
    k['active_stuck_with_reason_amount']=round(sum(float(r.get('amount') or 0) for r in active_with_reason),2)
    k['active_stuck_with_reason_pct']=round(len(active_with_reason)/len(active_rows)*100,1) if active_rows else 0
    k['active_stuck_with_reason_expected_month_count']=len(active_with_reason_expected_month)
    k['active_stuck_with_reason_expected_month_amount']=round(sum(float(r.get('amount') or 0) for r in active_with_reason_expected_month),2)
    k['active_stuck_with_reason_expected_month_pct']=round(len(active_with_reason_expected_month)/len(active_expected_month)*100,1) if active_expected_month else 0
    from collections import defaultdict
    def reason_rows(items, denominator):
        acc=defaultdict(lambda:{'count':0,'amount':0.0})
        for row in items:
            for reason in row.get('stuck_reasons') or []:
                acc[reason]['count']+=1
                acc[reason]['amount']+=float(row.get('amount') or 0)
        return [{'name':name,'count':value['count'],'amount':round(value['amount'],2),'pct':round(value['count']/denominator*100,1) if denominator else 0} for name,value in sorted(acc.items(),key=lambda t:(-t[1]['count'],t[0]))]
    p['dormant']={
        **p.get('dormant',{}),
        'all_with_reason_count':len(all_with_reason),
        'all_with_reason_amount':k['dormant_all_with_reason_amount'],
        'with_reason_count':len(with_reason),
        'with_reason_amount':k['dormant_with_reason_amount'],
        'with_reason_pct':k['dormant_with_reason_pct'],
        'reasons':reason_rows(rows,len(rows)),
        'all_reasons':reason_rows(all_rows,len(all_rows)),
    }
    p['active_stuck']={
        **p.get('active_stuck',{}),
        'all_reasons':reason_rows(active_with_reason,len(active_rows)),
        'expected_month_reasons':reason_rows(active_with_reason_expected_month,len(active_expected_month)),
        'all_count':len(active_rows),
        'expected_month_count':len(active_expected_month),
        'expected_month_rule':'Предполагаемая дата закрытия попадает в выбранный месяц',
    }
    return x


async def operational_snapshot(snap, details, month, compact=False):
    x = _apply_runtime(snap, details, month, compact=compact)
    sales_metrics = ((x.get("sales") or {}).get("overall") or {}).get("total", {}).get("metrics", {})
    if month in LEGACY_DEAL_AMOUNT_MONTHS:
        sales_amount = round(float(sales_metrics.get("sales_amount") or 0), 2)
        x.setdefault("sales", {})["financial_source"] = "deal_amount"
        x["clean_revenue"] = {
            "status": "deal_amount",
            "source": "OPPORTUNITY",
            "value": sales_amount,
            "incoming_amount": sales_amount,
            "contractor_amount": 0.0,
            "note": "Для июля и августа 2026 финансовые показатели считаются из суммы успешных сделок Bitrix (OPPORTUNITY).",
        }
        x["automatic_nps"] = cached_automatic_nps()
        x["automatic_nps_month"] = cached_automatic_nps(period="month")
        x["automatic_nps_current_month"] = cached_automatic_nps(period="current_month")
        schedule_automatic_nps_refresh()
        return x
    # Finance reconciliation may take much longer than the CRM snapshot.
    # Always render with the last valid result and update that card in the
    # background instead of delaying the whole dashboard.
    finance = cached_clean_revenue(month)
    schedule_clean_revenue_refresh(month)
    # Keep the dashboard-side contract safe for a cached/source response that
    # predates incoming_amount. This is the financial total displayed as
    # "Общая сумма поступлений": clean revenue + contractors.
    if finance.get("status") in {"online", "stale"}:
        try:
            if finance.get("incoming_amount") is None:
                basis = finance.get("deal_basis_value")
                if basis is None and finance.get("contractor_bank_paid") is None:
                    basis = finance["value"]
                if basis is not None:
                    finance["incoming_amount"] = round(float(basis) + float(finance["contractor_amount"]), 2)
        except (KeyError, TypeError, ValueError):
            pass
        # Recalculate old snapshots that used bank payouts, using the schedule
        # contractor reserve instead. Bank payouts remain a separate metric.
        try:
            gross = float(finance["incoming_amount"])
            scheduled = float(finance["contractor_amount"])
            finance["value"] = round(gross - scheduled, 2) if math.isfinite(gross) and math.isfinite(scheduled) else None
        except (KeyError, TypeError, ValueError):
            finance["value"] = None
    x["clean_revenue"] = finance
    x["automatic_nps"] = cached_automatic_nps()
    x["automatic_nps_month"] = cached_automatic_nps(period="month")
    x["automatic_nps_current_month"] = cached_automatic_nps(period="current_month")
    schedule_automatic_nps_refresh()
    return x


def compact_snapshot_payload(snapshot):
    """Keep the first screen small; sales drill-down data is fetched on demand."""
    result = {key: value for key, value in snapshot.items() if key != "sales"}
    sales = snapshot.get("sales")
    if not isinstance(sales, dict):
        return {**result, "sales": sales} if "sales" in snapshot else result

    compact = {
        key: sales[key]
        for key in ("overall", "stages", "active_deals_count", "preplan", "sale_filter", "classification", "available_sources", "financial_source")
        if key in sales
    }
    managers = []
    for manager in sales.get("managers") or []:
        if not isinstance(manager, dict):
            continue
        item = {"name": manager.get("name")}
        total = manager.get("total")
        if isinstance(total, dict):
            item["total"] = {"metrics": copy.deepcopy(total.get("metrics") or {})}
        managers.append(item)
    compact["managers"] = managers
    compact["details_loaded"] = False
    result["sales"] = compact
    return result


async def ensure_snapshot(month: str, period: str, force=False, custom_start: str = "", custom_end: str = ""):
    global last_error
    key = (month, period, custom_start or "", custom_end or "")
    ttl = 60 if month == current_month() else 300
    if not force and key in cache and time.monotonic() - cache_time.get(key, 0) < ttl:
        return cache[key]
    lock = locks.setdefault(key, asyncio.Lock())
    async with lock:
        if not force and key in cache and time.monotonic() - cache_time.get(key, 0) < ttl:
            return cache[key]
        try:
            if settings.demo_mode:
                snap = demo_snapshot(month, period)
                details = {"sales":{"leads":[],"deals":[]},"production":{}}
            else:
                source_overrides=storage.get_setting('sales_source_overrides',{})
                if not isinstance(source_overrides,dict): source_overrides={}
                snap = await build_snapshot(client, month, period, settings.timezone, custom_start, custom_end, source_overrides=source_overrides)
                details = snap.pop("_details", {})
                _capture_dormant_baseline(month, details)
            cache[key] = snap
            detail_cache[key] = details
            cache_time[key] = time.monotonic()
            if period == "month" and not custom_start and not custom_end:
                invalidate_derived_ranges(month)
            pkey=persistent_snapshot_key(month,period,custom_start,custom_end)
            # Persist both KPI snapshot and drilldown rows. This keeps
            # расшифровки usable immediately after Render redeploy.
            await asyncio.gather(
                asyncio.to_thread(storage.set_snapshot_cache,pkey,copy.deepcopy(snap)),
                asyncio.to_thread(storage.set_detail_snapshot_cache,pkey,copy.deepcopy(details)),
            )
            last_error = None
            return snap
        except Exception as e:
            last_error = str(e)
            if key in cache:
                old = dict(cache[key])
                old["ok"] = False
                old["error"] = str(e)
                return old
            raise


async def broadcast(payload):
    dead = []
    for q in list(subscribers):
        try:
            q.put_nowait(payload)
        except Exception:
            dead.append(q)
    for q in dead:
        subscribers.discard(q)


async def refresh_loop():
    global previous_month_refresh_at
    # Один стартовый snapshot. Недельные периоды грузятся только по запросу пользователя.
    # Полная страховочная сверка выполняется реже; события Bitrix могут триггерить её раньше.
    while True:
        try:
            await asyncio.wait_for(refresh_trigger.wait(), timeout=max(settings.refresh_seconds, 300))
            refresh_trigger.clear()
            await asyncio.sleep(0.8)
        except asyncio.TimeoutError:
            pass
        try:
            month = current_month()
            current, previous = prewarm_months(month)
            current_task = schedule_snapshot(*current, force=True)
            if current_task:
                await current_task
            schedule_clean_revenue_refresh(month)
            schedule_automatic_nps_refresh()
            # Jarvis retains its own one-hour recommendation cache. Calling it
            # from the existing dashboard heartbeat keeps the reactivation
            # queue warm even before a manager opens the Sales section.
            await load_jarvis_operations("reactivation-recommendations")
            if time.monotonic() - previous_month_refresh_at >= PREVIOUS_MONTH_REFRESH_SECONDS:
                previous_task = schedule_snapshot(*previous, force=True)
                if previous_task:
                    await previous_task
                previous_month_refresh_at = time.monotonic()
            await broadcast({"type": "refresh", "month": month})
        except Exception:
            pass


def _scheduled_report_due(now: datetime) -> bool:
    """Return whether the local business-time report window is open."""
    if now.weekday() >= 5:
        return False
    # A short window allows a restart at the scheduled minute without
    # producing a late report hours afterwards.
    scheduled_hour = 17 if now.weekday() == 4 else 18
    return now.hour == scheduled_hour and now.minute < 15


def _scheduled_weekly_report_due(now: datetime) -> bool:
    """Return whether the Friday weekly-report delivery window is open."""
    return now.weekday() == 4 and now.hour == 17 and now.minute < 15


def _single_named_record(records: list[dict[str, Any]], field: str, value: str, label: str) -> dict[str, Any]:
    matches = [record for record in records if str(record.get(field) or "").strip() == value]
    if len(matches) != 1:
        raise ValueError(f"{label}: найдено {len(matches)} совпадений вместо одного")
    return matches[0]


async def ensure_ekaterina_in_sales_department() -> None:
    """Add the exact Bitrix employee Екатерина to Продажи once, preserving departments."""
    migration_key = "2026-11-add-ekaterina-to-bitrix-sales-department"
    applied = storage.get_setting("bitrix_department_migrations", [])
    if not isinstance(applied, list):
        applied = []
    if migration_key in applied:
        return
    if not settings.bitrix_webhook.startswith("http"):
        logger.warning("Bitrix department migration skipped: BITRIX_WEBHOOK is not configured")
        return

    try:
        users, departments = await asyncio.gather(
            client.list_all("user.get", {
                "FILTER": {"ACTIVE": True, "NAME": "Екатерина"},
                "SELECT": ["ID", "NAME", "LAST_NAME", "UF_DEPARTMENT"],
            }),
            client.list_all("department.get", {"NAME": "Продажи"}),
        )
        employee = _single_named_record(users or [], "NAME", "Екатерина", "Сотрудник Екатерина")
        sales_department = _single_named_record(departments or [], "NAME", "Продажи", "Отдел Продажи")
        department_id = str(sales_department.get("ID") or "").strip()
        employee_id = str(employee.get("ID") or "").strip()
        if not department_id or not employee_id:
            raise ValueError("В Bitrix не получен ID сотрудника или отдела")

        department_ids = [str(item) for item in employee.get("UF_DEPARTMENT") or [] if str(item).strip()]
        if department_id not in department_ids:
            await client.call("user.update", {
                "ID": employee_id,
                "UF_DEPARTMENT": [*department_ids, department_id],
            })
            logger.info("Added Bitrix employee %s to Sales department %s", employee_id, department_id)
        else:
            logger.info("Bitrix employee %s is already in Sales department %s", employee_id, department_id)

        storage.set_setting("bitrix_department_migrations", [*applied, migration_key])
    except Exception as exc:
        # Keep the migration pending so a later service restart can retry after
        # a temporary Bitrix failure. No employee profile is changed on an
        # ambiguous employee or department match.
        logger.error("Could not add Екатерина to Bitrix Sales department: %s", exc)


async def scheduled_telegram_reports_loop():
    """Deliver the configured daily and, when enabled, weekly reports."""
    while True:
        try:
            config = storage.get_setting("telegram_report_schedule", {})
            now = datetime.now(ZoneInfo(settings.timezone))
            day = now.date().isoformat()
            if (
                isinstance(config, dict)
                and config.get("enabled")
                and config.get("chat_id")
                and config.get("last_sent_date") != day
                and _scheduled_report_due(now)
            ):
                try:
                    await deliver_telegram_reports(str(config["chat_id"]))
                except ReportDeliveryError as exc:
                    config["last_error"] = str(exc)
                    storage.set_setting("telegram_report_schedule", config)
                else:
                    config["last_sent_date"] = day
                    config["last_error"] = ""
                    storage.set_setting("telegram_report_schedule", config)
            if (
                isinstance(config, dict)
                and config.get("weekly_enabled")
                and config.get("chat_id")
                and _scheduled_weekly_report_due(now)
            ):
                week_start = (now.date() - timedelta(days=4)).isoformat()
                if config.get("last_weekly_sent_week") != week_start:
                    try:
                        await deliver_weekly_telegram_report(str(config["chat_id"]), week_start)
                    except ReportDeliveryError as exc:
                        config["last_weekly_error"] = str(exc)
                    else:
                        config["last_weekly_sent_week"] = week_start
                        config["last_weekly_error"] = ""
                    storage.set_setting("telegram_report_schedule", config)
        except Exception:
            pass
        await asyncio.sleep(30)


async def daily_sales_archive_loop():
    """Best-effort archive capture after each local calendar day closes."""
    while True:
        try:
            now = datetime.now(ZoneInfo(settings.timezone))
            due_day = daily_archive_due_date(now, settings.timezone)
            if due_day:
                await archive_daily_sales(due_day, captured_at=now.isoformat())
        except Exception:
            logger.exception("Daily sales archive capture failed")
        await asyncio.sleep(DAILY_SALES_ARCHIVE_CHECK_SECONDS)


def _previous_workday(value: date) -> date:
    value -= timedelta(days=1)
    while value.weekday() >= 5:
        value -= timedelta(days=1)
    return value


def _cabinet_evening_report_due(now: datetime) -> bool:
    return now.weekday() < 5 and now.hour == 18 and now.minute < 15


def _cabinet_evening_snapshot(workday: dict[str, Any], captured_at: str) -> dict[str, Any]:
    deals = workday.get("deals") or {}
    tasks = workday.get("tasks") or {}
    calls = workday.get("calls") or {}
    return {
        "date": str(workday.get("date") or ""),
        "captured_at": captured_at,
        "calls": {
            "successful_from_minute": int(calls.get("successful_from_minute") or 0),
            "target": int(calls.get("target") or 50),
            "remaining": int(calls.get("remaining") or 0),
        },
        "speed": {
            "overdue_tasks": int(tasks.get("overdue_count") or 0),
            "stage_breaches": int((workday.get("stage_sla") or {}).get("breached_count") or 0),
            "message": "Темп просел, если до нормы звонков остались действия или есть просроченные дела / нарушенные сроки этапов.",
        },
        "week_without_touch": list(deals.get("week_without_touch") or [])[:20],
        "capacity": dict(deals.get("capacity") or {}),
        "registry_alerts": list((workday.get("iso_suot") or {}).get("confirmed_gaps") or [])[:20],
    }


async def cabinet_evening_report_loop():
    """Persist a factual 18:00 manager snapshot once per business day."""
    while True:
        try:
            now = datetime.now(ZoneInfo(settings.timezone))
            if _cabinet_evening_report_due(now):
                managers = await _cabinet_managers()
                report_day = now.date().isoformat()
                for manager in managers:
                    user_id = str(manager.get("id") or "")
                    if not user_id.isdigit():
                        continue
                    key = f"cabinet_evening_report:v1:{report_day}:{user_id}"
                    if storage.get_setting(key, None):
                        continue
                    try:
                        workday = await _build_cabinet_workday(user_id, report_day, "day")
                        storage.set_setting(key, _cabinet_evening_snapshot(workday, now.isoformat()))
                    except Exception:
                        logger.exception("Manager evening report capture failed for %s", user_id)
        except Exception:
            logger.exception("Manager evening report scheduler failed")
        await asyncio.sleep(30)


def schedule_snapshot(month: str, period: str, force: bool=False, custom_start: str = "", custom_end: str = ""):
    key=(month,period,custom_start or "",custom_end or "")
    t=sync_tasks.get(key)
    if t and not t.done():
        return t
    async def runner():
        try:
            await ensure_snapshot(month,period,force=force,custom_start=custom_start,custom_end=custom_end)
            await broadcast({"type":"refresh","month":month,"period":period})
        except Exception:
            pass
        finally:
            sync_tasks.pop(key,None)
    t=asyncio.create_task(runner())
    sync_tasks[key]=t
    return t


@asynccontextmanager
async def lifespan(app: FastAPI):
    # The September production plan was captured before the temporary /tmp
    # database was wiped. Restore it once on the persistent disk, without ever
    # replacing a plan subsequently entered through the dashboard.
    restore_missing_production_plan(storage)
    restore_confirmed_september_dormant_baseline(storage)
    await ensure_ekaterina_in_sales_department()
    # Не блокируем запуск сервера тяжелой первой синхронизацией.
    task = asyncio.create_task(refresh_loop())
    global telegram_report_scheduler_task
    telegram_report_scheduler_task = asyncio.create_task(scheduled_telegram_reports_loop())
    daily_sales_archive_task = asyncio.create_task(daily_sales_archive_loop())
    global cabinet_evening_report_task
    cabinet_evening_report_task = asyncio.create_task(cabinet_evening_report_loop())
    refresh_trigger.set()
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass
    telegram_report_scheduler_task.cancel()
    try:
        await telegram_report_scheduler_task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass
    daily_sales_archive_task.cancel()
    try:
        await daily_sales_archive_task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass
    cabinet_evening_report_task.cancel()
    try:
        await cabinet_evening_report_task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass
    await client.close()


app = FastAPI(title="MAVIS Operational Dashboard", version="2.9.4", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def optional_password(request: Request, call_next):
    if is_public_path(request.url.path):
        return await call_next(request)
    role = request_access_role(request)
    if role:
        request.state.dashboard_access = role
        if role == MARKETER_ACCESS and not marketer_allowed_path(request.url.path):
            return JSONResponse(
                {"detail": "Доступ к этому разделу закрыт для роли «Маркетолог»"},
                status_code=403,
            )
        return await call_next(request)
    if request.url.path.startswith("/api/") or request.url.path == "/events":
        return JSONResponse({"detail": "AUTH_REQUIRED"}, status_code=401)
    return RedirectResponse("/login", status_code=302)


@app.get("/login", response_class=HTMLResponse)
async def login_page():
    if not access_control_enabled():
        return RedirectResponse("/")
    return HTMLResponse("""
<!doctype html><html lang='ru'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
<title>MAVIS · Вход</title><style>body{margin:0;background:#0c0f13;color:#f1f4f6;font-family:system-ui;display:grid;place-items:center;height:100vh}.box{width:min(390px,90vw);background:#12171d;border:1px solid #27303a;border-radius:16px;padding:26px}h1{margin:5px 0 18px;font-size:25px}label{display:block;color:#8f9aa6;font-size:12px;margin-bottom:7px}input{width:100%;box-sizing:border-box;background:#0c1116;border:1px solid #27303a;color:white;padding:12px;border-radius:9px}button{width:100%;margin-top:12px;padding:12px;border:0;border-radius:9px;font-weight:700}</style></head>
<body><form class='box' method='post'><div style='font-size:11px;letter-spacing:.16em;color:#8f9aa6'>MAVIS GROUP</div><h1>Операционный дашборд</h1><label>Пароль доступа</label><input name='password' type='password' autofocus><button>Открыть</button></form></body></html>
""")


@app.post("/login")
async def login(password: str = Form(...)):
    if not access_control_enabled():
        return RedirectResponse("/", status_code=303)
    role = ""
    if settings.view_password and secrets.compare_digest(password, settings.view_password):
        role = FULL_ACCESS
    elif settings.marketer_password and secrets.compare_digest(password, settings.marketer_password):
        role = MARKETER_ACCESS
    if role:
        token = session_token(role)
        if not token and settings.marketer_password:
            return HTMLResponse("Доступ временно не настроен: добавьте DASHBOARD_SESSION_SECRET", status_code=503)
        r = RedirectResponse("/", status_code=303)
        if token:
            r.set_cookie(ACCESS_COOKIE, token, httponly=True, secure=True, samesite="lax", max_age=60*60*24*30)
            r.delete_cookie("mavis_view")
        else:
            r.set_cookie("mavis_view", auth_hash(), httponly=True, secure=True, samesite="lax", max_age=60*60*24*30)
        return r
    return RedirectResponse("/login?error=1", status_code=303)


@app.post("/logout")
async def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(ACCESS_COOKIE)
    response.delete_cookie("mavis_view")
    response.delete_cookie(BITRIX_SESSION_COOKIE, samesite="none")
    return response


@app.post("/bitrix/install", response_class=HTMLResponse)
async def bitrix_install(request: Request):
    """Finish first installation without retaining the plaintext Bitrix token."""
    if not bitrix_local_app_ready():
        raise HTTPException(503, "Локальное приложение Bitrix24 ещё не настроено")
    form = await request.form()
    domain = str(form.get("DOMAIN") or form.get("domain") or request.query_params.get("DOMAIN") or "")
    application_token = str(form.get("APPLICATION_TOKEN") or form.get("application_token") or "")
    launch_token = str(form.get("AUTH_ID") or form.get("auth") or "")
    portal, user_id = await verify_bitrix_launch(domain, launch_token)
    if user_id not in director_ids(settings.bitrix_director_user_ids):
        raise HTTPException(403, "Устанавливать приложение могут только руководители")
    try:
        fingerprint = application_token_fingerprint(application_token, secret=settings.bitrix_local_session_secret)
    except ValueError:
        raise HTTPException(403, "Bitrix24 не передал токен установки")
    existing = stored_bitrix_application_fingerprint(portal)
    if existing and not secrets.compare_digest(existing, fingerprint):
        raise HTTPException(403, "Источник установки Bitrix24 не совпадает с зарегистрированным")
    if not existing:
        storage.set_setting(bitrix_local_token_key(portal), fingerprint)
    return HTMLResponse("""<!doctype html><html lang='ru'><head><meta charset='utf-8'>
    <title>MAVIS · Моя работа</title><script src='https://api.bitrix24.com/api/v1/'></script></head>
    <body><p>Подключаю кабинет…</p><script>BX24.init(function(){BX24.installFinish();});</script></body></html>""")


@app.post("/bitrix/launch")
async def bitrix_launch(request: Request):
    """Accept the Bitrix iframe launch form and immediately discard its token."""
    if not bitrix_local_app_ready():
        raise HTTPException(503, "Локальное приложение Bitrix24 ещё не настроено")
    form = await request.form()
    domain = str(form.get("DOMAIN") or form.get("domain") or request.query_params.get("DOMAIN") or "")
    application_token = str(form.get("APPLICATION_TOKEN") or form.get("application_token") or "")
    launch_token = str(form.get("AUTH_ID") or form.get("auth") or "")
    if not verified_bitrix_application_token(domain, application_token):
        raise HTTPException(403, "Bitrix24 не подтвердил источник запуска")
    portal, user_id = await verify_bitrix_launch(domain, launch_token)
    role = "director" if user_id in director_ids(settings.bitrix_director_user_ids) else "manager"
    token = issue_session(
        portal=portal,
        user_id=user_id,
        role=role,
        secret=settings.bitrix_local_session_secret,
        ttl_seconds=settings.bitrix_local_session_seconds,
    )
    response = RedirectResponse("/cabinet", status_code=303)
    response.set_cookie(
        BITRIX_SESSION_COOKIE,
        token,
        httponly=True,
        secure=True,
        samesite="none",
        max_age=max(60, min(settings.bitrix_local_session_seconds, 12 * 60 * 60)),
    )
    return response


@app.get("/cabinet-legacy", response_class=HTMLResponse)
async def legacy_cabinet(request: Request):
    require_bitrix_identity(request)
    return HTMLResponse(r"""<!doctype html><html lang='ru'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>MAVIS · Моя работа</title>
<style>:root{--ink:#16354a;--muted:#70889a;--line:#d9e6ed;--sky:#e9f8fc;--teal:#007f87;--mint:#dff7ef;--warn:#fff3dc;--danger:#fff0ef;background:#f3f7f9}*{box-sizing:border-box}body{margin:0;color:var(--ink);font-family:Inter,ui-sans-serif,system-ui,-apple-system,sans-serif;background:radial-gradient(circle at 85% 0,#e0f7f5 0,transparent 27rem),#f3f7f9}.shell{max-width:1480px;margin:auto;padding:24px;display:grid;grid-template-columns:260px minmax(0,1fr);gap:18px}.rail,.panel,.hero{background:#fff;border:1px solid var(--line);box-shadow:0 14px 42px #173d4b0b}.rail{border-radius:24px;padding:22px;height:max-content;position:sticky;top:16px}.brand{font-weight:900;letter-spacing:.11em;font-size:11px;color:var(--teal)}.avatar{width:66px;height:66px;margin:27px 0 12px;border-radius:20px;display:grid;place-items:center;background:linear-gradient(135deg,#d5f5ee,#cce8fb);font-weight:900;font-size:22px;color:#12677a}.rail h2{font-size:21px;margin:0 0 4px}.muted{color:var(--muted);font-size:13px;line-height:1.45}.nav{display:grid;gap:3px;margin:28px 0}.nav a{color:#456477;text-decoration:none;padding:10px;border-radius:10px;font-weight:700;font-size:14px}.nav a:hover{background:#edf7f8;color:var(--teal)}.badge{display:inline-block;background:#e7f5f3;color:#087776;border-radius:999px;padding:5px 9px;font-weight:800;font-size:12px}.main{min-width:0}.hero{border-radius:24px;padding:24px 28px;margin-bottom:18px;display:flex;justify-content:space-between;gap:18px;align-items:flex-start}.eyebrow{margin:0;color:#5d8191;font-size:11px;font-weight:900;letter-spacing:.13em;text-transform:uppercase}.hero h1{font-size:34px;letter-spacing:-.035em;margin:7px 0}.hero-actions{display:flex;gap:8px;align-items:center}.button{border:1px solid #bad8e4;background:#fff;color:#21536d;padding:10px 13px;border-radius:11px;font:inherit;font-weight:800;cursor:pointer}.button.primary{background:#0b7886;color:#fff;border-color:#0b7886}.kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-bottom:18px}.kpi{background:#fff;border:1px solid var(--line);border-radius:18px;padding:17px}.kpi.accent{background:linear-gradient(135deg,#e6faf7,#f7ffff)}.kpi small{color:var(--muted);font-weight:800}.kpi b{display:block;font-size:27px;margin-top:7px;letter-spacing:-.04em}.kpi em{font-style:normal;font-size:12px;color:#608091}.workspace{display:grid;grid-template-columns:1.25fr .9fr;gap:18px}.panel{border-radius:20px;padding:20px;min-width:0}.panel h2{font-size:18px;margin:0 0 4px;letter-spacing:-.02em}.panel-head{display:flex;justify-content:space-between;gap:12px;align-items:start;margin-bottom:16px}.stage-list,.task-list,.hint-list{display:grid;gap:8px}.row{display:grid;grid-template-columns:minmax(0,1fr) auto auto;gap:12px;align-items:center;padding:10px 0;border-top:1px solid #e7eef2;font-size:14px}.row:first-child{border-top:0}.row a{color:#175d78;font-weight:800;text-decoration:none}.chip{padding:5px 8px;border-radius:999px;background:#eaf4fa;color:#39718c;font-size:11px;font-weight:900}.risk{background:var(--danger);border-color:#f0cbc8}.warn{background:var(--warn)}.split{display:grid;grid-template-columns:1fr 1fr;gap:18px;margin-top:18px}.income{background:linear-gradient(135deg,#173b50,#1b6972);color:#fff}.income .muted{color:#d3edf0}.income strong{font-size:31px;letter-spacing:-.05em}.income .button{margin-top:13px}.calls{margin-top:18px}.calls iframe{display:block;width:100%;height:620px;border:1px solid var(--line);border-radius:14px;background:#f5fafb}.empty{padding:16px;border:1px dashed #bed4df;border-radius:12px;color:#617d8c;font-size:14px}.salary-form{display:none;margin-top:15px;padding-top:15px;border-top:1px solid #57909a}.salary-form.show{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}.salary-form label{font-size:11px;font-weight:800}.salary-form input{width:100%;margin-top:4px;border:1px solid #b7d4dc;border-radius:8px;padding:8px;background:#fff;color:#17354a}.notice{padding:12px 14px;border-radius:12px;background:#fff9e9;color:#76551e;font-size:13px;line-height:1.45}.preview{display:none}@media(max-width:1050px){.shell{grid-template-columns:1fr}.rail{position:static}.nav{grid-template-columns:repeat(4,auto);overflow:auto;margin:15px 0}.kpis{grid-template-columns:repeat(2,1fr)}}@media(max-width:720px){.shell{padding:12px}.hero{padding:18px;display:block}.hero h1{font-size:28px}.hero-actions{margin-top:12px}.workspace,.split{grid-template-columns:1fr}.kpis{grid-template-columns:1fr 1fr}.calls iframe{height:520px}.salary-form.show{grid-template-columns:1fr}}</style></head><body><div class='shell'><aside class='rail'><div class='brand'>MAVIS · МОЯ РАБОТА</div><div class='avatar' id='avatar'>М</div><h2 id='name'>Загружаю профиль</h2><p class='muted' id='role'>Личный кабинет менеджера</p><span class='badge'>Онлайн из Bitrix24</span><nav class='nav'><a href='#deals'>Сделки</a><a href='#tasks'>Дела</a><a href='#hints'>Подсказки</a><a href='#calls'>Звонки</a></nav><p class='muted'>В кабинете видны только ваши сделки, дела и звонки.</p></aside><main class='main'><header class='hero'><div><p class='eyebrow'>Рабочий стол · продажи</p><h1 id='headline'>Мой рабочий день</h1><p class='muted' id='subtitle'>Загружаю актуальные данные Bitrix24…</p></div><div class='hero-actions'><button class='button' onclick='load()'>Обновить</button><button id='preview' class='button preview' onclick='togglePreview()'>Смотреть как менеджер</button></div></header><section class='kpis' id='kpis'></section><section class='workspace'><article class='panel' id='deals'><div class='panel-head'><div><p class='eyebrow'>Воронка</p><h2>Мои сделки в работе</h2></div><span class='chip' id='deal-count'></span></div><div class='stage-list' id='stages'></div></article><article class='panel' id='tasks'><div class='panel-head'><div><p class='eyebrow'>Очередь</p><h2>Дела: сегодня и следующий рабочий день</h2></div></div><div class='task-list' id='tasks-list'></div></article></section><section class='split'><article class='panel income'><p class='eyebrow'>Мой доход</p><h2>Зарплата на сегодня</h2><strong id='salary'>Не настроено</strong><p class='muted' id='salary-note'>Руководитель задаёт базу, процент и личный план.</p><button class='button' id='salary-edit' onclick='showSalary()'>Настроить расчёт</button><form id='salary-form' class='salary-form' onsubmit='saveSalary(event)'><label>База / месяц<input name='monthly_base' type='number' min='0' step='0.01'></label><label>% от факта<input name='commission_percent' type='number' min='0' max='100' step='0.01'></label><label>План / месяц<input name='monthly_plan' type='number' min='0' step='0.01'></label><button class='button primary' type='submit'>Сохранить</button></form></article><article class='panel' id='hints'><p class='eyebrow'>Контроль качества</p><h2>Где нужна ваша реакция</h2><div class='hint-list' id='hints-list'></div></article></section><section class='panel calls' id='calls'><div class='panel-head'><div><p class='eyebrow'>Качество общения</p><h2>Мои звонки и разборы</h2><p class='muted'>Записи, оценка и рекомендации открываются прямо здесь.</p></div><span class='badge'>Только ваши звонки</span></div><iframe id='jarvis' title='Мои звонки и разборы' loading='lazy'></iframe></section></main></div><script>let preview=false,me=null,data=null;const q=s=>document.querySelector(s);const esc=v=>String(v??'').replace(/[&<>\"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',"'":'&#39;'}[c]));const money=v=>new Intl.NumberFormat('ru-RU',{maximumFractionDigits:0}).format(Number(v||0))+' BYN';const row=(item,meta='')=>`<div class='row'><a href='${esc(item.url||'#')}' target='_blank' rel='noopener'>${esc(item.title||item.name||'Без названия')}</a><span class='chip'>${esc(meta)}</span></div>`;async function load(){const suffix=preview?'?preview=manager':'';const [m,r,s]=await Promise.all([fetch('/api/cabinet/me'+suffix),fetch('/api/cabinet/workday'+suffix),fetch('/api/cabinet/salary'+suffix)]);me=await m.json();data=await r.json();const salary=await s.json();if(!r.ok){q('#subtitle').textContent=data.detail||'Данные временно недоступны';return}render(salary);q('#jarvis').src='/api/cabinet/listening'+suffix}function render(salary){const c=data.calls,d=data.deals,t=data.tasks,l=data.leads;const name=data.profile?.name||'Менеджер';q('#name').textContent=name;q('#avatar').textContent=name.split(/\s+/).map(x=>x[0]).slice(0,2).join('').toUpperCase();q('#headline').textContent='Здравствуйте, '+name.split(' ')[0];q('#subtitle').textContent='Данные Bitrix24 за '+data.date+' · обновлены сейчас';q('#role').textContent=me.role==='director'&&!preview?'Руководитель · полный доступ':'Менеджер по продажам';q('#preview').style.display=me.role==='director'&&!preview?'inline-block':'none';q('#salary-edit').style.display=me.role==='director'?'inline-block':'none';q('#kpis').innerHTML=[['Сделки в работе',d.active_count,'разбивка по этапам ниже'],['Новые лиды',l.month_count,'с начала месяца'],['План / факт',money(salary.monthly_plan||0)+' / '+money(d.fact_amount),'успешные сделки месяца'],['Предплан',money(d.preplan_amount),d.preplan_count+' сделок на этапах 10–12'],['Успешные звонки',c.successful_from_minute+' / '+c.target,'длительность от 1 минуты'],['Дела',t.today_count+' сегодня · '+t.tomorrow_count+' далее','выходные исключены'],['Просрочено',t.overdue_count+' дел · '+d.overdue_count+' сделок','нужно разобрать'],['Без дела',d.without_open_task_count,'сделок без открытого дела']].map((x,i)=>`<article class='kpi ${i===2?'accent':''}'><small>${x[0]}</small><b>${x[1]}</b><em>${x[2]}</em></article>`).join('');q('#deal-count').textContent=d.active_count+' в работе';q('#stages').innerHTML=d.stages?.length?d.stages.map(x=>`<div class='row'><span>${esc(x.name)}</span><b>${x.count}</b><span class='chip'>${money(x.amount)}</span></div>`).join(''):'<div class=empty>Открытых сделок нет.</div>';const tasks=[...t.today.map(x=>row(x,'сегодня')),...t.tomorrow.map(x=>row(x,'следующий рабочий день')),...t.overdue.slice(0,5).map(x=>row(x,'просрочено'))];q('#tasks-list').innerHTML=tasks.length?tasks.join(''):'<div class=empty>На сегодня и следующий рабочий день открытых дел нет.</div>';const hints=[...d.without_open_task.slice(0,3).map(x=>row(x,'создайте следующее дело')),...d.missing_source.slice(0,2).map(x=>row(x,'заполните источник')),...(data.iso_suot?.candidates||[]).slice(0,2).map(x=>row(x,'проверьте ИСО/СУОТ'))];q('#hints-list').innerHTML=hints.length?hints.join(''):'<div class=empty>Сейчас нет сделок без обязательного следующего действия.</div>';if(salary.configured){q('#salary').textContent=money(salary.today_amount);q('#salary-note').textContent='База на рабочие дни + '+salary.commission_percent+'% от факта '+money(d.fact_amount)+'.'}else{q('#salary').textContent='Не настроено';q('#salary-note').textContent='Руководитель ещё не задал правила расчёта для этого менеджера.'}const f=q('#salary-form');f.monthly_base.value=salary.monthly_base||'';f.commission_percent.value=salary.commission_percent||'';f.monthly_plan.value=salary.monthly_plan||''}function togglePreview(){preview=true;load()}function showSalary(){q('#salary-form').classList.toggle('show')}async function saveSalary(e){e.preventDefault();const f=e.currentTarget,p=Object.fromEntries(new FormData(f));p.user_id=data.user_id;const r=await fetch('/api/cabinet/salary',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(p)});if(!r.ok){alert((await r.json()).detail||'Не удалось сохранить');return}f.classList.remove('show');load()}load()</script></body></html>""")


@app.get("/cabinet", response_class=HTMLResponse)
async def cabinet(request: Request):
    require_bitrix_identity(request)
    return HTMLResponse(cabinet_html())

register_production_date_confirmation(app, client, storage, require_bitrix_identity, require_full_access)
register_acts_scan_requests(app, client, storage, require_full_access, request_bitrix_identity)


@app.get('/cabinet/production-date')
async def production_date_form(request: Request):
    require_bitrix_identity(request)
    return FileResponse(STATIC / 'production-date.html', media_type='text/html')


@app.get('/production-date-journal')
async def production_date_journal_page(request: Request):
    require_full_access(request)
    return FileResponse(STATIC / 'production-date-journal.html', media_type='text/html')


@app.get("/api/cabinet/me")
async def api_cabinet_me(request: Request):
    identity = require_bitrix_identity(request)
    return {"ok": True, "user_id": identity.user_id, "role": identity.role, "portal": identity.portal, "expires_at": identity.expires_at}


def _normalized_employee_name(value: Any) -> str:
    return re.sub(r"\\s+", " ", str(value or "").strip().casefold().replace("ё", "е"))


async def _cabinet_managers() -> list[dict[str, str]]:
    """Resolve the configured sales roster to current Bitrix IDs on the server."""
    configured_names = [*storage.team().get("managers", []), *SALES_BI_MANAGERS]
    wanted = {_normalized_employee_name(name) for name in configured_names if str(name).strip()}
    meta = await client.meta()
    users = meta.get("user_options") or []
    managers = [
        {"id": str(row.get("id") or ""), "name": str(row.get("name") or "")}
        for row in users
        if row.get("active") and _normalized_employee_name(row.get("name")) in wanted and str(row.get("id") or "").isdigit()
    ]
    return sorted({row["id"]: row for row in managers}.values(), key=lambda row: row["name"].casefold())


@app.get("/api/cabinet/iso-suot/gaps")
async def api_cabinet_iso_suot_gaps(request: Request):
    """Director-only, current registry opportunity list across Sales and Experts."""
    identity = require_bitrix_identity(request)
    if identity.role != "director":
        raise HTTPException(403, "Сводка ИСО/СУОТ доступна только руководителю")
    cached = bool(cabinet_iso_global_gap_cache and time.monotonic() - cabinet_iso_global_gap_cache[0] < 5 * 60)
    report = await _cached_active_iso_suot_gap_report(f"https://{identity.portal}")
    if request.query_params.get("compact") == "1" and report.get("ok"):
        try:
            offset = max(0, int(request.query_params.get("offset") or 0))
            limit = min(50, max(1, int(request.query_params.get("limit") or 50)))
        except ValueError:
            raise HTTPException(400, "Параметры offset и limit должны быть числами")
        companies = report.get("companies") or []
        report = {
            "ok": True,
            "summary": report.get("summary") or {},
            "total": len(companies),
            "companies": [
                {
                    "company": row.get("company"),
                    "unp": row.get("unp"),
                    "sales_deals": [{"title": deal.get("title"), "url": deal.get("url")} for deal in row.get("sales_deals") or []],
                    "expert_deals": [{"title": deal.get("title"), "url": deal.get("url")} for deal in row.get("expert_deals") or []],
                }
                for row in companies[offset:offset + limit]
            ],
        }
    return {**report, "cached": cached}


async def _cabinet_subject(request: Request) -> tuple[BitrixIdentity, str]:
    """Select a manager only for a verified director; managers always remain self-scoped."""
    identity = require_bitrix_identity(request)
    requested = str(request.query_params.get("manager_id") or "").strip()
    if not requested:
        return identity, identity.user_id
    if identity.role != "director":
        raise HTTPException(403, "Просмотр другого сотрудника доступен только руководителю")
    if not requested.isdigit():
        raise HTTPException(400, "Некорректный сотрудник")
    managers = await _cabinet_managers()
    if requested not in {row["id"] for row in managers}:
        raise HTTPException(403, "Сотрудник не входит в состав продаж")
    return identity, requested


@app.get("/api/cabinet/managers")
async def api_cabinet_managers(request: Request):
    identity = require_bitrix_identity(request)
    if identity.role != "director":
        raise HTTPException(403, "Список сотрудников доступен только руководителю")
    return {"ok": True, "managers": await _cabinet_managers()}


async def _refresh_cabinet_workday(user_id: str, selected_date: str, period: str, key: str):
    try:
        result = await asyncio.wait_for(
            _build_cabinet_workday(user_id, selected_date, period),
            timeout=180,
        )
        if not isinstance(result, dict) or not result.get("ok"):
            raise ValueError("Bitrix24 did not return a usable workday")
        cached = {"saved_at": time.time(), "data": result}
        cabinet_workday_cache[key] = cached
        try:
            storage.set_setting(key, cached)
        except Exception:
            logger.exception("Could not persist personal workday snapshot")
    except Exception:
        logger.exception("Personal Bitrix workday refresh failed")
    finally:
        cabinet_workday_refresh_tasks.pop(key, None)


@app.get("/api/cabinet/workday")
async def api_cabinet_workday(request: Request, date: str = Query(default=""), period: str = Query(default="day")):
    # The manager identity is always taken from a verified session, never a
    # browser-provided user ID. Directors may select only their sales roster.
    _, user_id = await _cabinet_subject(request)
    # The cabinet is a live daily workspace. Historical dates remain available
    # explicitly through the date selector, but never replace today's control
    # screen by default.
    selected_date = date or datetime.now(ZoneInfo(settings.timezone)).date().isoformat()
    try:
        datetime.strptime(selected_date, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(400, "Укажите дату в формате ГГГГ-ММ-ДД") from exc
    if period not in {"day", "week", "month"}:
        raise HTTPException(400, "Выберите период: день, неделя или месяц")
    key = f"cabinet_workday_snapshot_v5:{user_id}:{selected_date}:{period}"
    cached = cabinet_workday_cache.get(key)
    if not isinstance(cached, dict):
        try:
            cached = storage.get_setting(key, {})
        except Exception:
            cached = {}
        if isinstance(cached, dict) and isinstance(cached.get("data"), dict):
            cabinet_workday_cache[key] = cached

    timestamp = float((cached or {}).get("saved_at") or 0)
    age = time.time() - timestamp
    task = cabinet_workday_refresh_tasks.get(key)
    pending_ai_analysis = int((((cached or {}).get("data") or {}).get("deals") or {}).get("context_analysis_summary", {}).get("analyzing") or 0) > 0
    if (not task or task.done()) and (not timestamp or age > 120 or pending_ai_analysis):
        cabinet_workday_refresh_tasks[key] = asyncio.create_task(
            _refresh_cabinet_workday(user_id, selected_date, period, key)
        )

    if isinstance(cached, dict) and isinstance(cached.get("data"), dict):
        data = {**cached["data"], "snapshot_status": "fresh" if age <= 120 else "refreshing", "snapshot_saved_at": timestamp}
        now = datetime.now(ZoneInfo(settings.timezone))
        selected = datetime.strptime(selected_date, "%Y-%m-%d").date()
        report_day: date | None = None
        if selected < now.date():
            report_day = selected
        elif selected == now.date() and now.hour < 11:
            report_day = _previous_workday(now.date())
        elif selected == now.date() and now.hour >= 18:
            report_day = selected
        if report_day:
            report = storage.get_setting(f"cabinet_evening_report:v1:{report_day.isoformat()}:{user_id}", None)
            data["evening_report"] = report if isinstance(report, dict) else {"status": "pending", "date": report_day.isoformat(), "message": "Вечерний отчёт формируется после 18:00 рабочего дня."}
        else:
            data["evening_report"] = {"status": "hidden", "message": "Вечерний отчёт за предыдущий рабочий день виден до 11:00; старые отчёты откройте выбором даты."}
        return data
    return JSONResponse({"ok": False, "loading": True,
        "message": "Bitrix24 собирает данные. Это первый запуск; повторно открывать приложение не нужно."}, status_code=202)


_CALL_STATUS_REASON = {
    "pending": "Анализ Jarvis ещё не готов.",
    "excluded": "Jarvis исключил запись из оценки качества.",
    "needs_review": "Jarvis отметил звонок для проверки.",
}


def _call_text(value: Any, limit: int = 1800) -> str:
    """Keep untrusted integration text display-safe and bounded."""
    return re.sub(r"\s+", " ", str(value or "").strip())[:limit]


def _call_score(value: Any) -> float | None:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    return round(score, 1) if 0 <= score <= 10 else None


def _call_list(payload: dict[str, Any]) -> list[dict[str, Any]]:
    data = payload.get("data") if isinstance(payload, dict) else {}
    rows = data.get("calls") if isinstance(data, dict) else []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _public_personal_calls(payload: dict[str, Any], iso_call_alerts: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Return only card data a manager may see, never upstream credentials."""
    source = payload.get("data") if isinstance(payload, dict) else {}
    source = source if isinstance(source, dict) else {}
    calls = []
    for row in _call_list(payload)[:800]:
        activity_id = str(row.get("activityId") or row.get("activity_id") or row.get("id") or "").strip()
        if not activity_id or len(activity_id) > 80:
            continue
        deal_id = str(row.get("dealId") or row.get("deal_id") or "").strip()
        status = _call_text(row.get("status"), 40).lower() or "unknown"
        recommendation = _call_text(row.get("recommendation"), 1200)
        try:
            duration = max(0, min(int(float(row.get("durationSeconds") or row.get("duration_seconds") or 0)), 24 * 60 * 60))
        except (TypeError, ValueError):
            duration = 0
        iso = row.get("isoSuot") if isinstance(row.get("isoSuot"), dict) else row.get("iso_suot")
        iso = iso if isinstance(iso, dict) else {}
        confirmed = (iso_call_alerts or {}).get(activity_id) or {}
        iso_alert = bool(confirmed)
        calls.append({
            "activityId": activity_id,
            "client": _call_text(row.get("client"), 240) or "Неизвестный клиент",
            "created": _call_text(row.get("created"), 80),
            "dealId": deal_id if deal_id.isdigit() else "",
            "direction": "incoming" if str(row.get("direction") or "").lower() == "incoming" else "outgoing",
            "durationSeconds": duration,
            "score": _call_score(row.get("score")),
            "stage": _call_text(row.get("stage"), 180),
            "status": status,
            "recommendation": recommendation,
            "notScoredReason": _call_text(row.get("notScoredReason") or row.get("not_scored_reason"), 600) or (recommendation if status in {"pending", "excluded"} else _CALL_STATUS_REASON.get(status, "Причина не передана Jarvis.")),
            "isoSuotAlert": iso_alert,
            "isoSuotStatus": "confirmed_gap" if iso_alert else ("not_provided" if not iso else "no_confirmed_gap"),
            "isoSuotEvidence": _call_text(confirmed.get("reason"), 700) if iso_alert else "",
        })
    upstream_summary = source.get("summary") if isinstance(source.get("summary"), dict) else {}
    scored = [row for row in calls if row["score"] is not None]
    average = round(sum(row["score"] for row in scored) / len(scored), 1) if scored else None
    return {
        "ok": True,
        "status": str(payload.get("status") or "online"),
        "data": {
            "summary": {
                "calls": len(calls),
                "scored": len(scored),
                "unscored": len(calls) - len(scored),
                "averageScore": average,
                "upstreamCalls": upstream_summary.get("calls"),
            },
            "calls": calls,
            "contextAvailability": "crm_on_demand",
            "audioAvailability": "jarvis_embedded",
        },
    }


@app.get("/api/cabinet/calls")
async def api_cabinet_calls(request: Request):
    _, user_id = await _cabinet_subject(request)
    payload = await load_jarvis_operations("personal-calls", {"manager_id": user_id})
    if not payload.get("ok"):
        raise HTTPException(503, "Звонки Jarvis временно недоступны")
    cached = cabinet_iso_call_alert_cache.get(str(user_id))
    alerts = cached[1] if isinstance(cached, tuple) and time.monotonic() - cached[0] < 15 * 60 else {}
    return _public_personal_calls(payload, alerts)


@app.post("/api/cabinet/activity-action")
async def api_cabinet_activity_action(body: CabinetActivityAction, request: Request):
    """Update only an open CRM activity belonging to the current manager."""
    _, user_id = await _cabinet_subject(request)
    if body.action not in {"done", "in_progress", "tomorrow"} or not str(body.activity_id).isdigit():
        raise HTTPException(400, "Некорректное действие с CRM-делом")
    raw = await client.call("crm.activity.get", {"id": int(body.activity_id)})
    activity = raw.get("result") if isinstance(raw, dict) else {}
    owner_id = str((activity or {}).get("OWNER_ID") or "")
    if str((activity or {}).get("OWNER_TYPE_ID") or "") != "2" or not owner_id.isdigit():
        raise HTTPException(404, "CRM-дело не найдено")
    deal_raw = await client.call("crm.deal.get", {"id": int(owner_id)})
    deal = deal_raw.get("result") if isinstance(deal_raw, dict) else {}
    if str((deal or {}).get("ASSIGNED_BY_ID") or "") != str(user_id):
        raise HTTPException(403, "Можно менять только дела выбранного менеджера")
    fields: dict[str, Any] = {}
    if body.action == "done":
        fields["COMPLETED"] = "Y"
    elif body.action == "in_progress":
        fields["SUBJECT"] = str((activity or {}).get("SUBJECT") or "Дело в работе")
    else:
        tomorrow = datetime.now(ZoneInfo(settings.timezone)).date() + timedelta(days=1)
        while tomorrow.weekday() >= 5:
            tomorrow += timedelta(days=1)
        fields["DEADLINE"] = tomorrow.isoformat() + "T10:00:00"
    await client.call("crm.activity.update", {"id": int(body.activity_id), "fields": fields})
    return {"ok": True, "action": body.action}


async def _aiai_deal_context_summary(deal_id: str, context: dict[str, Any]) -> dict[str, Any]:
    """Summarise CRM context server-side; cache prevents charging per page open."""
    if not settings.aiai_api_key or not settings.aiai_context_model:
        return {"status": "not_configured", "message": "Анализ контекста AIAI.BY ещё не настроен на сервере."}
    cache_key = f"cabinet_aiai_context_v1:{deal_id}:{hashlib.sha256(json.dumps(context, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:20]}"
    cached = storage.get_setting(cache_key, {})
    if isinstance(cached, dict) and cached.get("summary"):
        return {"status": "online", "summary": str(cached["summary"]), "cached": True}
    prompt = (
        "Ты помощник менеджера по продажам. По фактам CRM подготовь короткую подсказку: "
        "1) кому и зачем звонить, 2) что сказать с пользы для клиента, 3) следующий конкретный шаг. "
        "Не выдумывай фактов и не обещай условия, которых нет в контексте. Ответ до 700 символов.\n\n"
        + json.dumps(context, ensure_ascii=False)
    )
    try:
        async with httpx.AsyncClient(timeout=18.0, follow_redirects=False) as session:
            response = await session.post(
                f"{settings.aiai_base_url}/chat/completions",
                headers={"Authorization": f"Bearer {settings.aiai_api_key}", "Content-Type": "application/json"},
                json={"model": settings.aiai_context_model, "temperature": 0, "max_tokens": 260, "messages": [{"role": "user", "content": prompt}]},
            )
        if response.status_code >= 400:
            logger.warning("AIAI context request failed: status=%s", response.status_code)
            return {"status": "unavailable", "message": "AIAI.BY временно не вернул анализ контекста."}
        data = response.json()
        summary = _call_text((((data.get("choices") or [{}])[0].get("message") or {}).get("content")), 700)
        if not summary:
            return {"status": "unavailable", "message": "AIAI.BY вернул пустой анализ контекста."}
        storage.set_setting(cache_key, {"summary": summary, "provider": "aiai", "model": settings.aiai_context_model})
        return {"status": "online", "summary": summary, "cached": False}
    except (httpx.HTTPError, ValueError, TypeError):
        logger.warning("AIAI context request failed without a response")
        return {"status": "unavailable", "message": "AIAI.BY временно недоступен для анализа контекста."}


def _aiai_json(value: Any) -> dict[str, Any]:
    """Accept a small JSON object even if the model wrapped it in a code fence."""
    raw = str(value or "").strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1] if "\n" in raw else ""
        raw = raw.rsplit("```", 1)[0].strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        decoded = json.loads(raw[start:end + 1])
    except (ValueError, TypeError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


async def _aiai_deal_action_analysis(deal_id: str, context: dict[str, Any]) -> dict[str, Any]:
    """Analyse one deal from CRM facts and call text; never invent an agreement."""
    if not settings.aiai_api_key or not settings.aiai_context_model:
        return {"status": "not_configured", "message": "AIAI.BY не настроен на сервере."}
    prompt = (
        "Ты анализируешь одну сделку отдела продаж. Используй ТОЛЬКО переданные факты CRM, "
        "комментарии и текст разбора/транскрипта звонков. Ничего не додумывай. Верни строго JSON без Markdown: "
        '{"summary":"до 450 символов", "priority":"high|normal|low", "needs_action":true|false, '
        '"explicit_next_contact":true|false, "next_contact_date":"YYYY-MM-DD или пусто", '
        '"agreement_evidence":"короткая точная опора из фактов или пусто"}. '
        "explicit_next_contact=true только если в фактах прямо указаны действие связи и конкретная дата. "
        "Если у звонка нет текста/разбора, не делай выводов о содержании звонка и укажи это в summary.\n\n"
        + json.dumps(context, ensure_ascii=False)
    )
    try:
        async with cabinet_deal_analysis_semaphore:
            async with httpx.AsyncClient(timeout=24.0, follow_redirects=False) as session:
                response = await session.post(
                    f"{settings.aiai_base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {settings.aiai_api_key}", "Content-Type": "application/json"},
                    json={"model": settings.aiai_context_model, "temperature": 0, "max_tokens": 380, "messages": [{"role": "user", "content": prompt}]},
                )
        if response.status_code >= 400:
            logger.warning("AIAI deal analysis failed: status=%s", response.status_code)
            return {"status": "unavailable", "message": "AIAI.BY временно не вернул анализ сделки."}
        raw = (((response.json().get("choices") or [{}])[0].get("message") or {}).get("content"))
        parsed = _aiai_json(raw)
        summary = _call_text(parsed.get("summary"), 500)
        if not summary:
            return {"status": "unavailable", "message": "AIAI.BY вернул анализ в неподдерживаемом формате."}
        priority = str(parsed.get("priority") or "normal").lower()
        priority = priority if priority in {"high", "normal", "low"} else "normal"
        result: dict[str, Any] = {
            "status": "online", "provider": "aiai", "model": settings.aiai_context_model,
            "summary": summary, "priority": priority, "needs_action": bool(parsed.get("needs_action")),
        }
        if parsed.get("explicit_next_contact") is True:
            try:
                next_date = date.fromisoformat(str(parsed.get("next_contact_date") or ""))
            except ValueError:
                next_date = None
            evidence = _call_text(parsed.get("agreement_evidence"), 500)
            if next_date and evidence:
                result["agreement"] = {
                    "date": next_date.isoformat(), "source": "анализ AIAI.BY", "evidence": evidence,
                }
        return result
    except (httpx.HTTPError, ValueError, TypeError):
        logger.warning("AIAI deal analysis failed without a response")
        return {"status": "unavailable", "message": "AIAI.BY временно недоступен для анализа сделки."}


def _deal_analysis_context(row: dict[str, Any], jarvis_calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Bound the context so every active deal can be analysed independently."""
    call_facts = []
    for call in jarvis_calls[-5:]:
        text = "\n".join(
            _call_text(call.get(field), 1400)
            for field in ("transcript", "analysis", "summary", "recommendation", "agreement", "nextStep", "next_step")
            if call.get(field)
        )
        call_facts.append({
            "created": _call_text(call.get("created") or call.get("CALL_START_DATE"), 80),
            "status": _call_text(call.get("status"), 60), "text": text[:1800],
        })
    return {
        "deal": {key: row.get(key) for key in ("id", "title", "company", "stage_name", "amount", "service", "source", "created", "last_touch_at")},
        "crm_comment": _call_text(row.get("comments"), 1800),
        "recent_completed_crm_activities": list(row.get("recent_touches") or [])[:3],
        "related_jarvis_calls": call_facts,
    }


async def _hydrate_portfolio_context_analysis(workday: dict[str, Any], user_id: str) -> dict[str, dict[str, Any]]:
    """Attach cached AIAI results and queue analysis for every changed active deal."""
    deals = workday.setdefault("deals", {})
    active = list(deals.get("active") or [])[:100]
    payload = await load_jarvis_operations("personal-calls", {"manager_id": str(user_id)})
    calls_by_deal: dict[str, list[dict[str, Any]]] = {}
    if payload.get("ok"):
        for call in _call_list(payload):
            deal_id = str(call.get("dealId") or call.get("deal_id") or "")
            if deal_id:
                calls_by_deal.setdefault(deal_id, []).append(call)
    analyses: list[dict[str, Any]] = []
    agreements: dict[str, dict[str, Any]] = {}

    async def run_analysis(cache_key: str, deal_id: str, context: dict[str, Any]) -> None:
        try:
            result = await _aiai_deal_action_analysis(deal_id, context)
            if result.get("status") == "online":
                storage.set_setting(cache_key, result)
                # The background result belongs in the next cabinet snapshot,
                # not after the normal two-minute CRM freshness window.
                for snapshot_key, snapshot in list(cabinet_workday_cache.items()):
                    if f":{user_id}:" in snapshot_key and isinstance(snapshot, dict):
                        snapshot["saved_at"] = 0
                await broadcast({"type": "cabinet_deal_analysis", "deal_id": deal_id})
        except Exception:
            logger.exception("Background AIAI deal analysis failed for %s", deal_id)
        finally:
            cabinet_deal_analysis_tasks.pop(cache_key, None)

    for row in active:
        deal_id = str(row.get("id") or "")
        if not deal_id.isdigit():
            continue
        context = _deal_analysis_context(row, calls_by_deal.get(deal_id, []))
        fingerprint = hashlib.sha256(json.dumps(context, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:20]
        cache_key = f"cabinet_deal_analysis:v1:{deal_id}:{fingerprint}"
        cached = storage.get_setting(cache_key, {})
        if isinstance(cached, dict) and cached.get("status") == "online":
            analysis = dict(cached)
        elif not settings.aiai_api_key or not settings.aiai_context_model:
            analysis = {"status": "not_configured", "message": "AIAI.BY не настроен на сервере."}
        else:
            analysis = {"status": "analyzing", "message": "Собираю анализ комментариев, CRM-дел и связанных звонков."}
            task = cabinet_deal_analysis_tasks.get(cache_key)
            if not task or task.done():
                cabinet_deal_analysis_tasks[cache_key] = asyncio.create_task(run_analysis(cache_key, deal_id, context))
        item = {**row, "analysis": analysis}
        analyses.append(item)
        if isinstance(analysis.get("agreement"), dict):
            agreements[deal_id] = {"status": "online", "agreement": analysis["agreement"]}
    deals["context_analysis"] = analyses
    deals["context_analysis_summary"] = {
        "total": len(analyses), "ready": sum(row["analysis"].get("status") == "online" for row in analyses),
        "analyzing": sum(row["analysis"].get("status") == "analyzing" for row in analyses),
        "jarvis_status": "online" if payload.get("ok") else "unavailable",
        "definition": "Для каждой активной сделки AIAI.BY анализирует комментарии CRM, последние завершённые дела и текст связанных звонков Jarvis. Результат обновляется только при изменении контекста.",
    }
    workday.setdefault("availability", {})["deal_context_analysis"] = "online" if payload.get("ok") else "partial"
    return agreements


def _normalize_unp(value: Any) -> str:
    """A Belarusian UNP is nine digits; names must never be used as a fallback."""
    if isinstance(value, (list, tuple, set)):
        return next((unp for item in value if (unp := _normalize_unp(item))), "")
    if isinstance(value, dict):
        return next((
            unp for key in ("VALUE", "value", "VALUE_TEXT", "valueText")
            if (unp := _normalize_unp(value.get(key)))
        ), "")
    digits = re.sub(r"\D", "", str(value or ""))
    return digits if len(digits) == 9 else ""


def _company_unp_field_codes(fields: Any) -> list[str]:
    """Find the UNP field across Bitrix field metadata variants.

    Bitrix portals return localized custom-field labels under different keys
    (``title``, ``formLabel``, etc.).  Looking only at ``title`` silently
    produced an empty result on this portal, which in turn looked like there
    were no registry gaps.
    """
    if isinstance(fields, dict):
        pairs = fields.items()
    elif isinstance(fields, list):
        pairs = ((item.get("name") or item.get("id") or item.get("code"), item) for item in fields if isinstance(item, dict))
    else:
        return []
    result: list[str] = []
    for code, meta in pairs:
        if not code:
            continue
        text = json.dumps(meta or {}, ensure_ascii=False, sort_keys=True).casefold().replace("ё", "е")
        if "унп" in text or "учетн" in text and "плательщ" in text:
            result.append(str(code))
    return list(dict.fromkeys(result))


async def _company_unps(company_ids: list[Any]) -> dict[str, str]:
    """Read the configured Company UNP field without guessing its custom ID."""
    ids = list(dict.fromkeys(str(value) for value in company_ids if str(value).isdigit()))
    if not ids:
        return {}
    try:
        fields_response = await client.call("crm.company.fields")
        fields = fields_response.get("result") if isinstance(fields_response, dict) else {}
        unp_fields = _company_unp_field_codes(fields)
        if not unp_fields:
            return {}
        rows = await client.list_all(
            "crm.company.list",
            {"filter": {"@ID": ids}, "select": ["ID", *unp_fields]},
        )
    except Exception:
        logger.warning("Company UNP lookup failed", exc_info=True)
        return {}
    values: dict[str, str] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        unp = next((_normalize_unp(row.get(field)) for field in unp_fields if _normalize_unp(row.get(field))), "")
        if unp:
            values[str(row.get("ID") or "")] = unp
    return values


async def _registry_context(unp_value: Any) -> dict[str, Any]:
    """Read the registry by an exact UNP only; company-name matches are unsafe."""
    unp = _normalize_unp(unp_value)
    if not unp:
        return {"status": "not_provided", "message": "УНП компании не заполнен: проверка реестра не выполнялась."}
    cache_key = unp
    cached = cabinet_registry_cache.get(cache_key)
    if isinstance(cached, tuple) and time.monotonic() - cached[0] < 15 * 60:
        return dict(cached[1])
    try:
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=False) as session:
            response = await session.get("https://mavis-registry.onrender.com/api/search", params={"q": unp})
        if response.status_code >= 400:
            result = {"status": "unavailable", "message": "Реестр временно не ответил."}
            cabinet_registry_cache[cache_key] = (time.monotonic(), result)
            return result
        items = (response.json() or {}).get("items") or []
        if not items:
            result = {"status": "not_found", "message": "Компания не найдена в опубликованном реестре."}
            cabinet_registry_cache[cache_key] = (time.monotonic(), result)
            return result
        exact = next((item for item in items if isinstance(item, dict) and _normalize_unp(item.get("unp")) == unp), None)
        if not exact:
            result = {"status": "not_found", "message": "Компания с этим УНП не найдена в опубликованном реестре.", "unp": unp}
            cabinet_registry_cache[cache_key] = (time.monotonic(), result)
            return result
        result = {"status": "online", "entity_id": _call_text(exact.get("id"), 80), "name": _call_text(exact.get("name"), 240), "unp": unp}
        cabinet_registry_cache[cache_key] = (time.monotonic(), result)
        return result
    except (httpx.HTTPError, ValueError, TypeError):
        result = {"status": "unavailable", "message": "Реестр временно недоступен."}
        cabinet_registry_cache[cache_key] = (time.monotonic(), result)
        return result


def _intake_owner_ids() -> list[str]:
    configured = storage.get_setting("cabinet_intake_owner_ids", [])
    if isinstance(configured, str):
        configured = re.split(r"[\s,;]+", configured)
    values = [str(item).strip() for item in configured] if isinstance(configured, list) else []
    values = [value for value in values if value.isdigit()]
    # The configured sales leaders are the safe default. The setting can narrow
    # this list to a dedicated intake administrator without exposing all deals.
    return list(dict.fromkeys(values or list(director_ids(settings.bitrix_director_user_ids))))


def _intake_priority(row: dict[str, Any]) -> tuple[int, str]:
    text = " ".join(str(row.get(key) or "") for key in ("TITLE", "COMMENTS", "STAGE_ID")).casefold()
    if any(word in text for word in ("бис", "разреш", "лиценз", "аттестат", "инспекц", "ик", "спк")):
        return 0, "Сначала: в названии или комментарии есть разрешительный документ / БИС. Проверьте срок и свяжитесь с клиентом."
    if "холод" in text or "входящ" in text or "заявк" in text:
        return 1, "Новый входящий или холодный контакт — свяжитесь до конца дня."
    return 2, "Свободная активная сделка из разрешённой очереди."


async def _cabinet_capacity_candidates(workday: dict[str, Any]) -> dict[str, Any]:
    deals = workday.get("deals") or {}
    active = int(deals.get("active_count") or 0)
    target = int(deals.get("target_active_count") or 70)
    if active >= target:
        return {"status": "not_needed", "active_count": active, "target": target, "needed": 0, "candidates": []}
    owners = _intake_owner_ids()
    if not owners:
        return {"status": "unavailable", "active_count": active, "target": target, "needed": target - active, "candidates": [], "message": "Не настроен ответственный за очередь «Новые» / «Реанимация»."}
    fields = ["ID", "TITLE", "COMPANY_TITLE", "CATEGORY_ID", "STAGE_ID", "OPPORTUNITY", "COMMENTS", "DATE_CREATE", "MOVED_TIME", "ASSIGNED_BY_ID"]
    jobs = [
        client.deal_list({"CATEGORY_ID": category, "ASSIGNED_BY_ID": owner, "CLOSED": "N"}, fields)
        for owner in owners for category in (0, 20)
    ]
    results = await asyncio.gather(*jobs, return_exceptions=True)
    candidates: list[dict[str, Any]] = []
    for result in results:
        if not isinstance(result, list):
            continue
        for raw in result:
            if not isinstance(raw, dict) or not str(raw.get("ID") or "").isdigit():
                continue
            rank, reason = _intake_priority(raw)
            candidates.append({
                "id": str(raw.get("ID")), "title": _call_text(raw.get("TITLE"), 240),
                "company": _call_text(raw.get("COMPANY_TITLE"), 240), "stage": _call_text(raw.get("STAGE_ID"), 120),
                "amount": money(raw), "url": f"{client.portal.rstrip('/')}/crm/deal/details/{raw.get('ID')}/",
                "source_queue": "Реанимация" if str(raw.get("CATEGORY_ID") or "") == "20" else "Новые",
                "priority_rank": rank, "reason": reason,
            })
    candidates.sort(key=lambda row: (int(row["priority_rank"]), -float(row["amount"] or 0), row["title"]))
    return {"status": "online", "active_count": active, "target": target, "needed": target - active, "candidates": candidates[:max(8, min(20, target - active))]}


def _is_iso_suot_service(value: Any) -> bool:
    text = re.sub(r"\s+", " ", str(value or "").casefold().replace("ё", "е"))
    return bool(re.search(r"(?:\biso\b|исо|суот)", text))


def _active_iso_suot_deal(row: dict[str, Any], products: dict[str, list[Any]], portal: str) -> dict[str, Any]:
    """Normalise one active deal and determine ISO/SUOT from CRM service or products."""
    deal_id = str(row.get("ID") or "")
    product_names = [
        item.get("PRODUCT_NAME") or item.get("NAME") or item.get("productName") or ""
        for item in products.get(deal_id, [])
        if isinstance(item, dict)
    ]
    values = [row.get(F_SERVICE), row.get("TITLE"), *product_names]
    return {
        "id": deal_id,
        "title": _call_text(row.get("TITLE"), 240) or "Без названия",
        "service": _call_text(row.get(F_SERVICE), 240),
        "has_iso_suot": any(_is_iso_suot_service(value) for value in values),
        "url": f"{portal.rstrip('/')}/crm/deal/details/{deal_id}/" if deal_id.isdigit() and portal else "",
    }


async def _active_iso_suot_gap_report(portal: str = "") -> dict[str, Any]:
    """Find registry gaps only after checking active Sales and Expert deals.

    This report is intentionally independent of Jarvis.  A missed call analysis
    must never hide a company with no published ISO/SUOT registry record.
    """
    fields = ["ID", "TITLE", "COMPANY_ID", "COMPANY_TITLE", "CATEGORY_ID", F_SERVICE]
    sales, experts = await asyncio.gather(
        client.deal_list({"CATEGORY_ID": 0, "CLOSED": "N"}, fields),
        client.deal_list({"CATEGORY_ID": 28, "CLOSED": "N"}, fields),
    )
    sales = [row for row in sales if isinstance(row, dict)] if isinstance(sales, list) else []
    experts = [row for row in experts if isinstance(row, dict)] if isinstance(experts, list) else []
    all_deals = list({str(row.get("ID") or ""): row for row in [*sales, *experts] if str(row.get("ID") or "").isdigit()}.values())
    products = await client.product_rows_many(all_deals) if all_deals else {}

    companies: dict[str, dict[str, Any]] = {}
    for funnel, rows in (("sales", sales), ("expert", experts)):
        for raw in rows:
            company_id = str(raw.get("COMPANY_ID") or "")
            if not company_id.isdigit():
                continue
            company = companies.setdefault(company_id, {
                "company_id": company_id,
                "company": _call_text(raw.get("COMPANY_TITLE"), 240) or "Компания без названия",
                "sales_deals": [], "expert_deals": [], "has_active_iso_suot": False,
            })
            deal = _active_iso_suot_deal(raw, products, portal)
            company[f"{funnel}_deals"].append(deal)
            company["has_active_iso_suot"] = bool(company["has_active_iso_suot"] or deal["has_iso_suot"])

    unps = await _company_unps(list(companies))
    registry_candidates = [company for company in companies.values() if not company["has_active_iso_suot"] and unps.get(company["company_id"])]
    semaphore = asyncio.Semaphore(8)

    async def lookup(company: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        async with semaphore:
            return company["company_id"], await _registry_context(unps[company["company_id"]])

    registry_pairs = await asyncio.gather(*(lookup(company) for company in registry_candidates), return_exceptions=True)
    registry = {
        company_id: result
        for pair in registry_pairs
        if isinstance(pair, tuple)
        for company_id, result in [pair]
        if isinstance(result, dict)
    }
    gaps = []
    unavailable = 0
    for company in registry_candidates:
        status = registry.get(company["company_id"], {"status": "unavailable", "message": "Реестр временно недоступен."})
        if status.get("status") == "unavailable":
            unavailable += 1
        if status.get("status") != "not_found":
            continue
        gaps.append({
            **company,
            "unp": unps[company["company_id"]],
            "registry": status,
            "reason": "По точному УНП компания не найдена в опубликованном реестре, а в открытых сделках продаж и экспертов нет ИСО/СУОТ.",
        })
    gaps.sort(key=lambda row: (row["company"].casefold(), row["company_id"]))
    return {
        "ok": True,
        "summary": {
            "active_deals_scanned": len(all_deals),
            "companies_scanned": len(companies),
            "companies_with_exact_unp": sum(1 for company_id in companies if unps.get(company_id)),
            "excluded_with_active_iso_suot": sum(1 for company in companies.values() if company["has_active_iso_suot"]),
            "companies_without_registry": len(gaps),
            "registry_unavailable": unavailable,
        },
        "companies": gaps,
    }


async def _refresh_active_iso_suot_gap_report(portal: str = "") -> None:
    """Refresh the expensive cross-funnel scan without holding a browser request open."""
    global cabinet_iso_global_gap_cache, cabinet_iso_global_gap_error
    try:
        report = await _active_iso_suot_gap_report(portal)
    except Exception as exc:
        cabinet_iso_global_gap_error = (time.monotonic(), str(exc) or "Не удалось обновить список.")
        logger.warning("Cross-funnel ISO/SUOT registry refresh failed", exc_info=True)
        return
    cabinet_iso_global_gap_cache = (time.monotonic(), report)
    cabinet_iso_global_gap_error = None


async def _cached_active_iso_suot_gap_report(portal: str = "") -> dict[str, Any]:
    """Return a bounded cached report and refresh it in the background when stale."""
    global cabinet_iso_global_gap_cache, cabinet_iso_global_gap_task, cabinet_iso_global_gap_error
    cached = cabinet_iso_global_gap_cache
    if cached and time.monotonic() - cached[0] < 5 * 60:
        return cached[1]
    if not cabinet_iso_global_gap_task or cabinet_iso_global_gap_task.done():
        cabinet_iso_global_gap_task = asyncio.create_task(_refresh_active_iso_suot_gap_report(portal))
    error = cabinet_iso_global_gap_error
    if error and time.monotonic() - error[0] < 5 * 60:
        return {"ok": False, "status": "unavailable", "summary": {}, "companies": [], "message": f"Сверка ИСО/СУОТ временно недоступна: {error[1]}"}
    return {"ok": False, "status": "building", "summary": {}, "companies": [], "message": "Собираю список по открытым сделкам продаж, экспертов и реестрам. Обновите страницу через минуту."}


async def _company_prior_iso_sales(company_ids: list[Any]) -> dict[str, bool | None]:
    """Use company IDs, never names, to find an existing ISO/SUOT sale."""
    ids = list(dict.fromkeys(str(value) for value in company_ids if str(value).isdigit()))
    if not ids:
        return {}
    try:
        meta, rows = await asyncio.gather(
            client.meta(),
            client.deal_list({"@COMPANY_ID": ids, "CLOSED": "Y"}, ["ID", "COMPANY_ID", "STAGE_ID", F_SERVICE]),
        )
        successful = set()
        from .metrics import successful_sale_stage_ids
        won_stages = successful_sale_stage_ids(meta if isinstance(meta, dict) else {})
        candidates = [row for row in rows if isinstance(row, dict) and str(row.get("STAGE_ID") or "") in won_stages]
        try:
            products = await client.product_rows_many(candidates)
        except Exception:
            products = {}
        for row in candidates:
            values = [row.get(F_SERVICE)]
            values.extend(item.get("PRODUCT_NAME") or item.get("NAME") or "" for item in products.get(str(row.get("ID") or ""), []) if isinstance(item, dict))
            if any(_is_iso_suot_service(value) for value in values):
                successful.add(str(row.get("COMPANY_ID") or ""))
        # False means the full company history was checked and contains no ISO/SUOT sale.
        return {company_id: company_id in successful for company_id in ids}
    except Exception:
        logger.warning("Company sales history lookup failed", exc_info=True)
        # An unavailable history is not evidence that the company never bought ISO/SUOT.
        # Keep it distinct from a confirmed False so a red signal is never speculative.
        return {company_id: None for company_id in ids}


async def _manager_iso_suot_offers(user_id: str, deal_ids: list[Any]) -> dict[str, dict[str, Any]]:
    """Return the latest explicit Jarvis offer result for each linked deal."""
    wanted = {str(value) for value in deal_ids if str(value).isdigit()}
    if not wanted:
        return {}
    payload = await load_jarvis_operations("personal-calls", {"manager_id": str(user_id)})
    if not payload.get("ok"):
        return {}
    latest: dict[str, tuple[str, dict[str, Any]]] = {}
    for row in _call_list(payload):
        deal_id = str(row.get("dealId") or row.get("deal_id") or "")
        if deal_id not in wanted:
            continue
        iso = row.get("isoSuot") if isinstance(row.get("isoSuot"), dict) else row.get("iso_suot")
        if not isinstance(iso, dict) or not isinstance(iso.get("offered"), bool):
            continue
        created = str(row.get("created") or row.get("CALL_START_DATE") or "")
        current = latest.get(deal_id)
        if current is None or created >= current[0]:
            latest[deal_id] = (created, {"offered": iso.get("offered"), "activity_id": str(row.get("activityId") or row.get("activity_id") or row.get("id") or ""), "created": created})
    return {deal_id: data for deal_id, (_, data) in latest.items()}


def _deferred_call_agreement(row: dict[str, Any], reference: date) -> dict[str, str] | None:
    """Accept only an explicit callback date from Jarvis, never a generic score."""
    direct_fields = ("nextContactDate", "next_contact_date", "followUpDate", "follow_up_date")
    for field in direct_fields:
        raw = str(row.get(field) or "").strip()
        if not raw:
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
        except ValueError:
            continue
        return {"date": parsed.isoformat(), "source": "разбор Jarvis", "evidence": _call_text(row.get("agreement") or row.get("nextStep") or row.get("next_step") or raw, 500)}
    # Jarvis may return the conclusion in one of several text fields. The
    # parser still requires an actual date and a contact action before using it.
    text = "\n".join(
        _call_text(row.get(field), 1200)
        for field in ("agreement", "nextStep", "next_step", "followUp", "follow_up", "summary", "recommendation", "transcript", "analysis")
        if row.get(field)
    )
    promised = _comment_follow_up_date(text, reference)
    if not promised:
        return None
    return {"date": promised.isoformat(), "source": "разбор Jarvis", "evidence": _call_text(text, 500)}


async def _manager_deferred_demand_call_agreements(user_id: str, deal_ids: list[Any], reference: date) -> tuple[dict[str, dict[str, Any]], str]:
    """Read the latest explicit callback agreement from the manager's own calls."""
    wanted = {str(value) for value in deal_ids if str(value).isdigit()}
    if not wanted:
        return {}, "online"
    payload = await load_jarvis_operations("personal-calls", {"manager_id": str(user_id)})
    if not payload.get("ok"):
        return {}, "unavailable"
    latest: dict[str, tuple[str, dict[str, str]]] = {}
    for row in _call_list(payload):
        deal_id = str(row.get("dealId") or row.get("deal_id") or "")
        if deal_id not in wanted:
            continue
        agreement = _deferred_call_agreement(row, reference)
        if not agreement:
            continue
        created = str(row.get("created") or row.get("CALL_START_DATE") or "")
        current = latest.get(deal_id)
        if current is None or created >= current[0]:
            latest[deal_id] = (created, agreement)
    return {deal_id: {"status": "online", "agreement": agreement} for deal_id, (_, agreement) in latest.items()}, "online"


def _hydrate_deferred_demand_agreements(workday: dict[str, Any], call_agreements: dict[str, dict[str, Any]], reference: date, call_status: str = "online") -> None:
    """Make deferred demand actionable from an explicit agreement, not last touch."""
    deals = workday.setdefault("deals", {})
    deferred = list(deals.get("deferred_demand") or [])
    priorities = list(deals.get("priorities") or [])
    for row in deferred:
        deal_id = str(row.get("id") or "")
        comment_date = _comment_follow_up_date(row.get("comments"), reference)
        comment_agreement = (
            {"date": comment_date.isoformat(), "source": "комментарий CRM", "evidence": _call_text(row.get("comments"), 500)}
            if comment_date else None
        )
        call_info = call_agreements.get(deal_id) or {}
        call_agreement = call_info.get("agreement") if isinstance(call_info.get("agreement"), dict) else None
        # The latest analyzed call is the most direct confirmation. If it does
        # not contain a date, it cannot erase an explicit CRM agreement.
        agreement = call_agreement or comment_agreement
        row["agreement"] = agreement or {}
        if not agreement:
            row["agreement_status"] = "requires_review" if call_status == "online" else "call_analysis_unavailable"
            row["priority"] = "Отложенный спрос: договорённость не подтверждена"
            row["reason"] = (
                "Договорённость о следующей связи не подтверждена: комментарий и связанные разборы звонков не содержат конкретной даты. "
                "Последнее касание не заменяет договорённость: уточните срок с клиентом и создайте CRM-дело."
                if call_status == "online" else
                "Разбор связанных звонков Jarvis временно недоступен. Не считайте последнее касание договорённостью: проверьте комментарий и зафиксируйте дату связи."
            )
            priorities.append(row)
            continue
        try:
            promised = date.fromisoformat(str(agreement.get("date") or ""))
        except ValueError:
            row["agreement_status"] = "requires_review"
            row["priority"] = "Отложенный спрос: проверьте договорённость"
            row["reason"] = "В разборе есть упоминание следующего контакта, но дата не распознана. Зафиксируйте её отдельным CRM-делом."
            priorities.append(row)
            continue
        row["due"] = promised.isoformat()
        row["reason"] = f"Договорённость о связи: {promised.strftime('%d.%m.%Y')} · источник: {agreement.get('source') or 'CRM'}. Последнее касание не заменяет новую договорённость."
        if promised <= reference:
            row["agreement_status"] = "contact_due"
            row["priority"] = "Отложенный спрос: срок связи наступил"
            priorities.append(row)
        else:
            row["agreement_status"] = "scheduled"
    priorities.sort(key=lambda item: (item.get("priority") != "Отложенный спрос: срок связи наступил", item.get("due") or "9999-12-31", item.get("title") or ""))
    deals["priorities"] = priorities[:50]
    workday.setdefault("availability", {})["deferred_demand"] = call_status


async def _hydrate_cabinet_registry(workday: dict[str, Any], user_id: str = "") -> None:
    """Attach manager-relevant ISO/SUOT gaps from the cross-funnel registry scan."""
    iso = workday.get("iso_suot") or {}
    candidates = list(iso.get("candidates") or [])[:20]
    try:
        report = await _cached_active_iso_suot_gap_report(client.portal)
    except Exception:
        logger.warning("Cross-funnel ISO/SUOT registry scan failed", exc_info=True)
        report = {"ok": False, "summary": {}, "companies": []}
    gaps_by_company = {
        str(row.get("company_id") or ""): row
        for row in report.get("companies", [])
        if isinstance(row, dict)
    }
    gaps = []
    for row in candidates:
        gap = gaps_by_company.get(str(row.get("company_id") or ""))
        if not gap:
            continue
        row.update({
            "unp": gap.get("unp", ""),
            "registry": gap.get("registry", {}),
            "priority": "Проверить ИСО/СУОТ",
            "reason": gap.get("reason") or "В открытых сделках продаж и экспертов нет ИСО/СУОТ, а по точному УНП компания не найдена в опубликованном реестре.",
        })
        gaps.append(row)
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    registry_unavailable = int(summary.get("registry_unavailable") or 0)
    iso.update({
        "status": "unavailable" if not report.get("ok") else ("partial" if registry_unavailable else "online"),
        "message": "Проверка идёт по точному УНП и всем открытым сделкам продаж и экспертов. Анализ звонков Jarvis на этот список не влияет.",
        "candidates": candidates,
        "confirmed_gaps": gaps,
        "global_summary": summary,
    })
    workday["iso_suot"] = iso
    workday.setdefault("availability", {})["iso_suot_registry"] = iso["status"]
    if gaps:
        priorities = list((workday.get("deals") or {}).get("priorities") or [])
        workday["deals"]["priorities"] = [*gaps, *priorities][:50]
    cabinet_iso_call_alert_cache[str(user_id)] = (time.monotonic(), {})


async def _build_cabinet_workday(user_id: str, selected_date: str, period: str) -> dict[str, Any]:
    workday = await build_personal_workday(client, user_id, selected_date, settings.timezone, period)
    selected = datetime.strptime(selected_date, "%Y-%m-%d").date()
    deferred_rows = list((workday.get("deals") or {}).get("deferred_demand") or [])
    deferred_task = _manager_deferred_demand_call_agreements(user_id, [row.get("id") for row in deferred_rows], selected)
    registry_task = _hydrate_cabinet_registry(workday, user_id)
    portfolio_task = _hydrate_portfolio_context_analysis(workday, user_id)
    deferred_result, _, portfolio_result = await asyncio.gather(deferred_task, registry_task, portfolio_task, return_exceptions=True)
    ai_agreements = portfolio_result if isinstance(portfolio_result, dict) else {}
    if isinstance(deferred_result, tuple):
        agreements, call_status = deferred_result
        # An explicit Jarvis agreement is primary; AIAI fills the gap only
        # when Jarvis has no usable analysis for that related call.
        _hydrate_deferred_demand_agreements(workday, {**ai_agreements, **agreements}, selected, call_status)
    else:
        _hydrate_deferred_demand_agreements(workday, ai_agreements, selected, "unavailable")
    month_key = selected.strftime("%Y-%m")
    payroll = storage.get_setting(payroll_settings_key(str(user_id), month_key), {})
    payroll = payroll if isinstance(payroll, dict) else {}
    plan = max(0.0, float(payroll.get("plan") or 0))
    month_days = monthrange(selected.year, selected.month)[1]
    elapsed_until = min(selected.day, month_days)
    elapsed_workdays = sum(date(selected.year, selected.month, day).weekday() < 5 for day in range(1, elapsed_until + 1))
    total_workdays = sum(date(selected.year, selected.month, day).weekday() < 5 for day in range(1, month_days + 1))
    fact = float((workday.get("deals") or {}).get("fact_amount") or 0)
    remaining_workdays = max(0, total_workdays - elapsed_workdays)
    actual_daily = round(fact / elapsed_workdays, 2) if elapsed_workdays else None
    needed_daily = round(max(0.0, plan - fact) / remaining_workdays, 2) if plan and remaining_workdays else None
    projected = round((actual_daily or 0.0) * total_workdays, 2) if actual_daily is not None else None
    workday.setdefault("deals", {})["plan_forecast"] = {
        "plan": round(plan, 2), "fact": round(fact, 2), "elapsed_workdays": elapsed_workdays,
        "total_workdays": total_workdays, "remaining_workdays": remaining_workdays,
        "actual_daily": actual_daily, "needed_daily": needed_daily, "projected": projected,
        "status": "not_configured" if not plan else "online",
        "definition": "Факт — успешные сделки менеджера за месяц; темп и прогноз считаются только по рабочим дням выбранного месяца.",
    }
    try:
        workday.setdefault("deals", {})["capacity"] = await _cabinet_capacity_candidates(workday)
    except Exception:
        logger.exception("Manager intake candidates unavailable")
        workday.setdefault("deals", {})["capacity"] = {"status": "unavailable", "candidates": [], "message": "Очередь «Новые» / «Реанимация» временно недоступна."}
    return workday


@app.get("/api/cabinet/calls/{activity_id}/context")
async def api_cabinet_call_context(activity_id: str, request: Request):
    """Return small CRM context only after the call is verified in this manager's Jarvis feed."""
    _, user_id = await _cabinet_subject(request)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", activity_id):
        raise HTTPException(400, "Некорректный идентификатор звонка")
    payload = await load_jarvis_operations("personal-calls", {"manager_id": user_id})
    if not payload.get("ok"):
        raise HTTPException(503, "Звонки Jarvis временно недоступны")
    call = next((row for row in _public_personal_calls(payload)["data"]["calls"] if row["activityId"] == activity_id), None)
    if not call:
        raise HTTPException(404, "Звонок не найден в личном журнале")
    if not call["dealId"]:
        return {"ok": True, "status": "no_deal", "message": "У звонка нет связанной сделки, поэтому контекст CRM недоступен."}
    try:
        # Metadata is only used to make field values readable; it must not
        # serially delay the deal card itself.
        raw, meta = await asyncio.gather(
            client.call("crm.deal.get", {"id": int(call["dealId"])}),
            client.meta(),
        )
        deal = raw.get("result") if isinstance(raw, dict) else {}
        if not isinstance(deal, dict):
            raise ValueError("invalid deal")
    except Exception:
        logger.exception("Personal call CRM context unavailable")
        return {"ok": True, "status": "unavailable", "message": "Bitrix24 сейчас не передал контекст этой сделки."}
    context = {
        "title": _call_text(deal.get("TITLE"), 240),
        "stage": _call_text((meta.get("statuses") or {}).get(str(deal.get("STAGE_ID") or "")) or deal.get("STAGE_ID"), 180),
        "amount": money(deal),
        "source": _call_text(source_name(meta, deal) or deal.get("SOURCE_ID"), 180),
        "service": _call_text(deal.get(F_SERVICE), 240),
        "comments": _call_text(deal.get("COMMENTS"), 1600),
        "updated": _call_text(deal.get("DATE_MODIFY"), 80),
    }
    company_unps = await _company_unps([deal.get("COMPANY_ID")])
    ai_summary, registry = await asyncio.gather(
        _aiai_deal_context_summary(call["dealId"], context),
        _registry_context(company_unps.get(str(deal.get("COMPANY_ID") or ""))),
    )
    return {
        "ok": True,
        "status": "online",
        "deal": {"id": call["dealId"], **context},
        "ai_context": ai_summary,
        "registry": registry,
        "jarvis": {
            "transcript": "Jarvis не передал транскрипт этой записи в интеграционный ответ.",
            "audio": "Прослушка открывается ниже во встроенном, ограниченном менеджером интерфейсе Jarvis.",
        },
    }


@app.get("/api/cabinet/calls/{activity_id}/review")
async def api_cabinet_call_review(activity_id: str, request: Request):
    """Open the exact Jarvis call card after proving it belongs to this manager."""
    _, user_id = await _cabinet_subject(request)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", activity_id):
        raise HTTPException(400, "Некорректный идентификатор звонка")
    payload = await load_jarvis_operations("personal-calls", {"manager_id": user_id})
    if not payload.get("ok"):
        raise HTTPException(503, "Звонки Jarvis временно недоступны")
    if not any(row["activityId"] == activity_id for row in _public_personal_calls(payload)["data"]["calls"]):
        raise HTTPException(404, "Звонок не найден в личном журнале")
    base = urlparse(settings.jarvis_operations_url.rstrip("/"))
    if base.scheme != "https" or not base.netloc:
        raise HTTPException(503, "Прослушка Jarvis временно недоступна")
    return RedirectResponse(f"{base.scheme}://{base.netloc}/calls/{activity_id}", status_code=302)


@app.get("/api/cabinet/listening")
async def api_cabinet_listening(request: Request):
    identity, user_id = await _cabinet_subject(request)
    preview = user_id != identity.user_id
    payload = jarvis_embed_payload(
        role="manager" if preview or identity.role != "director" else "director",
        user_id=user_id if preview or identity.role != "director" else "",
    )
    if not isinstance(payload, dict) or not payload.get("ok") or not payload.get("url"):
        raise HTTPException(503, "Прослушка Джарвиса временно недоступна")
    return RedirectResponse(str(payload["url"]), status_code=302)


def _cabinet_salary_key(user_id: str) -> str:
    return f"cabinet_salary:{str(user_id)}"


def _cabinet_salary(user_id: str, report_date: str, fact_amount: float = 0.0) -> dict[str, Any]:
    current = datetime.fromisoformat(report_date).date()
    # Payroll is the one editable monthly source of truth. The previous
    # cabinet_salary key is retained only as a read fallback for old records.
    payroll_raw = storage.get_setting(payroll_settings_key(str(user_id), current.strftime("%Y-%m")), {})
    legacy_raw = storage.get_setting(_cabinet_salary_key(user_id), {})
    payroll_raw = payroll_raw if isinstance(payroll_raw, dict) else {}
    legacy_raw = legacy_raw if isinstance(legacy_raw, dict) else {}
    base = max(0.0, float(payroll_raw.get("base", legacy_raw.get("monthly_base")) or 0))
    percent = max(0.0, min(100.0, float(legacy_raw.get("commission_percent") or 0)))
    plan = max(0.0, float(payroll_raw.get("plan", legacy_raw.get("monthly_plan")) or 0))
    days = [current.replace(day=day) for day in range(1, monthrange(current.year, current.month)[1] + 1)]
    workdays = [day for day in days if day.weekday() < 5]
    passed = [day for day in workdays if day <= current]
    daily_base = base / len(workdays) * len(passed) if workdays else 0.0
    return {"configured": bool(base or percent or plan), "monthly_base": round(base, 2), "commission_percent": round(percent, 2), "monthly_plan": round(plan, 2), "today_amount": round(daily_base + max(0.0, float(fact_amount)) * percent / 100, 2), "formula": "План и оклад берутся из помесячных условий вкладки «Зарплата»."}


@app.get("/api/cabinet/salary")
async def api_cabinet_salary(request: Request, date: str = Query(default=""), fact_amount: float = Query(default=0)):
    _, user_id = await _cabinet_subject(request)
    selected_date = date or datetime.now(ZoneInfo(settings.timezone)).date().isoformat()
    return _cabinet_salary(user_id, selected_date, fact_amount)


@app.put("/api/cabinet/salary")
async def api_cabinet_salary_save(body: CabinetSalaryBody, request: Request):
    identity = require_bitrix_identity(request)
    if identity.role != "director":
        raise HTTPException(403, "Настройки расчёта зарплаты доступны только руководителю")
    if not str(body.user_id).isdigit() or body.monthly_base < 0 or body.monthly_plan < 0 or not 0 <= body.commission_percent <= 100:
        raise HTTPException(400, "Проверьте параметры расчёта зарплаты")
    values = {"monthly_base": round(body.monthly_base, 2), "commission_percent": round(body.commission_percent, 2), "monthly_plan": round(body.monthly_plan, 2)}
    storage.set_setting(_cabinet_salary_key(body.user_id), values)
    return {"ok": True, **values}


register_cabinet_payroll(app, storage, require_bitrix_identity, _cabinet_subject, _cabinet_managers, settings.timezone, client)

@app.middleware("http")
async def no_cache_frontend(request: Request, call_next):
    response = await call_next(request)
    if request.url.path in {"/", "/cabinet"} or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

@app.get("/")
async def index():
    return FileResponse(
        STATIC / "index.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/manifest.webmanifest")
async def manifest():
    return FileResponse(
        STATIC / "manifest.webmanifest",
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/service-worker.js")
async def service_worker():
    return FileResponse(
        STATIC / "service-worker.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@app.get("/health")
async def health():
    return {
        "ok": True,
        "bitrix_configured": bool(settings.bitrix_webhook),
        "last_error": last_error,
        "version": "2.9.3",
        "storage": storage.backend_name,
        "supabase_configured": bool(settings.supabase_url and settings.supabase_key),
        "storage_error": storage.last_remote_error or "",
    }


@app.get("/api/snapshot")
async def api_snapshot(
    request: Request,
    month: str = Query(default=""),
    period: str = Query(default="month", pattern="^(month|this_week|last_week|custom)$"),
    custom_start: str = "",
    custom_end: str = "",
    compact: bool = False,
):
    month = month or current_month()
    key=(month,period,custom_start or "",custom_end or "")
    if period == "custom" and (not custom_start or not custom_end):
        return JSONResponse({"detail":"Для своего периода укажи дату начала и дату окончания"},status_code=400)
    # Stale-while-revalidate: если snapshot есть, отдаём его мгновенно.
    if key in cache:
        ttl=60 if month==current_month() else 600
        stale=time.monotonic()-cache_time.get(key,0)>=ttl
        if stale:
            schedule_snapshot(month,period,force=True,custom_start=custom_start,custom_end=custom_end)
        result = {**await operational_snapshot(cache[key], detail_cache.get(key,{}), month), "syncing": bool(sync_tasks.get(key) and not sync_tasks[key].done())}
        if is_marketer(request):
            result = marketer_snapshot(result)
        return compact_snapshot_payload(result) if compact else result
    # Render memory is empty after restart/redeploy. Try durable Supabase snapshot
    # first and refresh Bitrix in background.
    if await warm_snapshot_from_storage(month,period,custom_start,custom_end):
        schedule_snapshot(month,period,force=True,custom_start=custom_start,custom_end=custom_end)
        result = {**await operational_snapshot(cache[key],detail_cache.get(key,{}),month),"syncing":True,"cached_snapshot":True}
        if is_marketer(request):
            result = marketer_snapshot(result)
        return compact_snapshot_payload(result) if compact else result

    schedule_snapshot(month,period,force=False,custom_start=custom_start,custom_end=custom_end)
    return JSONResponse({
        "ok": False, "loading": True, "month_key": month, "period": period,
        "message": "Первичная синхронизация Bitrix выполняется в фоне"
    }, status_code=202)


@app.get("/api/sales-section")
async def api_sales_section(
    month: str = Query(default=""),
    period: str = Query(default="month", pattern="^(month|this_week|last_week|custom)$"),
    custom_start: str = "",
    custom_end: str = "",
):
    """Return the heavy sales tree only when the user opens the sales section."""
    month = month or current_month()
    key = (month, period, custom_start or "", custom_end or "")
    if period == "custom" and (not custom_start or not custom_end):
        return JSONResponse({"detail": "Для своего периода укажи дату начала и дату окончания"}, status_code=400)
    if key not in cache:
        derived = await derive_snapshot_from_month_cache(month, period, custom_start, custom_end)
        warmed = period == "month" and await warm_snapshot_from_storage(month, period, custom_start, custom_end)
        if not derived and not warmed:
            schedule_snapshot(month, period, force=False, custom_start=custom_start, custom_end=custom_end)
            return JSONResponse({"ok": False, "loading": True, "message": "Детализация продаж готовится в фоне"}, status_code=202)
    if key not in detail_cache:
        await warm_details_from_storage(month, period, custom_start, custom_end)
    sales = _apply_runtime(cache[key], detail_cache.get(key, {}), month).get("sales") or {}
    return {"ok": True, "month_key": month, "period": period, "sales": sales}


@app.get("/api/sales-daily")
async def api_sales_daily(request: Request, date: str = Query(default="")):
    require_full_access(request)
    selected_date = date or datetime.now(ZoneInfo(settings.timezone)).date().isoformat()
    try:
        return await load_daily_sales(selected_date)
    except ValueError as exc:
        raise HTTPException(400, "Укажите дату в формате ГГГГ-ММ-ДД") from exc
    except Exception as exc:
        logger.exception("Daily sales report unavailable")
        raise HTTPException(503, "Ежедневный отчёт Bitrix временно недоступен") from exc


@app.get("/api/sales-daily-finance")
async def api_sales_daily_finance(request: Request, date: str = Query(default="")):
    require_full_access(request)
    selected_date = date or datetime.now(ZoneInfo(settings.timezone)).date().isoformat()
    try:
        return await load_daily_sales_finance(selected_date)
    except ValueError as exc:
        raise HTTPException(400, "Укажите дату в формате ГГГГ-ММ-ДД") from exc
    except Exception as exc:
        logger.exception("Daily sales finance unavailable")
        raise HTTPException(503, "Финансовые данные за день временно недоступны") from exc


@app.get("/api/sales-calls")
async def api_sales_calls():
    return await load_jarvis_operations("sales-calls")


@app.get("/api/reactivation-recommendations")
async def api_reactivation_recommendations(request: Request):
    require_full_access(request)
    return await load_jarvis_operations("reactivation-recommendations")


@app.post("/api/reactivation-recommendations/{deal_id}/reactivate")
async def api_reactivate_recommendation(deal_id: str, request: Request):
    require_full_access(request)
    return await reactivate_jarvis_deal(deal_id)


def jarvis_embed_payload(*, role: str = "dashboard", user_id: str = "") -> dict[str, Any]:
    """Build a short-lived, role-bound Jarvis handoff without exposing its secret."""
    base_url = settings.jarvis_operations_url.rstrip("/")
    target = urlparse(base_url)
    if not base_url or target.scheme != "https" or not target.netloc or not settings.jarvis_operations_token:
        return {"ok": False, "status": "not_configured"}
    if role not in {"dashboard", "director", "manager"}:
        return {"ok": False, "status": "invalid_role"}
    if role == "manager" and not str(user_id).isdigit():
        return {"ok": False, "status": "invalid_manager"}
    issued_at = int(time.time())
    signature = hmac.new(
        settings.jarvis_operations_token.encode("utf-8"),
        f"mavis-dashboard-embed:{issued_at}:{role}:{user_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "ok": True,
        "url": f"{base_url}/dashboard-embed?{urlencode({'ts': issued_at, 'sig': signature, 'role': role, 'user_id': user_id})}",
    }


@app.get("/api/jarvis")
async def api_jarvis():
    """Build a short-lived signed Jarvis team entry for the main dashboard."""
    payload = jarvis_embed_payload()
    if not payload.get("ok"):
        return JSONResponse(payload, status_code=503)
    return payload


@app.get("/api/crm-audit")
async def api_crm_audit():
    return await load_jarvis_operations("crm-audit")


@app.get("/api/marketing")
async def api_marketing(month: str = ""):
    return await load_jarvis_operations("marketing", {"month": month or current_month()})


@app.get("/api/acts-experts")
async def api_acts_experts(month: str = "", force: bool = False):
    try:
        return await load_acts_experts(month or current_month(), force=force)
    except Exception:
        return JSONResponse({"ok": False, "error": "acts_experts_unavailable"}, status_code=503)


@app.get("/api/drilldown")
async def drilldown(
    scope: str, metric: str, month: str = "", period: str = "month", period_type: str = "current",
    manager: str | None = None, group: str | None = None, source: str | None = None, product: str | None = None,
    expert: str | None = None, stage: str | None = None, reason: str | None = None, week: int | None = None, day: int | None = None,
    custom_start: str = "", custom_end: str = "", offset: int = 0, limit: int = 500,
):
    month = month or current_month(); key=(month,period,custom_start or "",custom_end or "")
    if key not in detail_cache or not detail_cache.get(key):
        restored=await warm_details_from_storage(month,period,custom_start,custom_end)
        if not restored:
            schedule_snapshot(month,period,force=False,custom_start=custom_start,custom_end=custom_end)
            return JSONResponse({
                "loading":True,
                "message":"Расшифровка восстанавливается в фоне"
            },status_code=202)
    details=detail_cache.get(key,{})
    if scope == "sales":
        rows=filter_sales_details(details.get("sales",{}), metric, period_type, manager, group, source, product, week, stage, day)
    elif scope == "production":
        rows=filter_prod_details(details.get("production",{}), metric, expert, product, stage, reason, week, day)
        if metric.startswith('dormant') or metric=='dormant_count':
            selected=_dormant_stages((cache.get(key,{}) or {}).get('available_dormant_stages') or [])
            if selected:rows=[r for r in rows if r.get('stage') in selected]
    else: raise HTTPException(400,"scope должен быть sales или production")
    rows=sorted(rows,key=lambda r:(r.get("close") or r.get("created") or "", r.get("id") or ""),reverse=True)
    limit=max(20,min(int(limit),1000));offset=max(0,int(offset))
    return {"count":len(rows),"offset":offset,"limit":limit,"rows":rows[offset:offset+limit]}



class TeamBody(BaseModel):
    role: str
    name: str
    admin_key: str = ""


class ActualContractorFactBody(BaseModel):
    salesDealId: str
    productionDealId: str = ""
    contractor: str
    otherContractor: str = ""
    actualAmount: float
    factDate: str = ""
    reason: str = ""

class TeamVisibilityBody(BaseModel):
    month: str
    role: str
    name: str
    hidden: bool
    admin_key: str = ""

class KeyTaskMemberBody(BaseModel):
    id: str
    name: str
    admin_key: str = ""

class KeyTaskBody(BaseModel):
    title: str
    responsible_id: str = ""
    deadline: str = ""
    priority: str = "normal"
    project_id: str = ""
    executor_ids: list[str] = []
    watcher_ids: list[str] = []
    status: str = "new"
    description: str = ""
    links: list[dict[str, str]] = []
    created_by_profile_id: str = ""
    recurrence: str = "none"
    backlog: bool = False
    planned_hours: float = 0
    actual_hours: float = 0

class KeyTaskPatchBody(BaseModel):
    title: str | None = None
    responsible_id: str | None = None
    deadline: str | None = None
    priority: str | None = None
    project_id: str | None = None
    executor_ids: list[str] | None = None
    watcher_ids: list[str] | None = None
    status: str | None = None
    description: str | None = None
    links: list[dict[str, str]] | None = None
    recurrence: str | None = None
    backlog: bool | None = None
    planned_hours: float | None = None
    actual_hours: float | None = None
    archived: bool | None = None
    changed_by_profile_id: str = ""

class KeyTaskBulkBody(BaseModel):
    task_ids: list[str]
    status: str | None = None
    deadline: str | None = None
    responsible_id: str | None = None
    add_executor_id: str | None = None
    changed_by_profile_id: str = ""

class TaskCommentBody(BaseModel):
    text: str
    author_profile_id: str

class TaskProfileBody(BaseModel):
    name: str
    role: str = ""

class TaskProfilePatchBody(BaseModel):
    name: str | None = None
    role: str | None = None

class TaskProjectBody(BaseModel):
    name: str

class TaskProjectPatchBody(BaseModel):
    archived: bool

class TaskStatusBody(BaseModel):
    name: str

class TaskStatusPatchBody(BaseModel):
    name: str | None = None
    auto_assign_profile_id: str | None = None
    sla_days: int | None = None

class TaskStatusDeleteBody(BaseModel):
    move_to_status_id: str

class TaskTemplateBody(BaseModel):
    name: str
    title: str
    description: str
    priority: str = "normal"

class TaskSavedViewBody(BaseModel):
    name: str
    profile_id: str
    filters: dict[str, str] = {}

class DashboardChatBody(BaseModel):
    question: str
    month: str = ""
    period: str = "month"
    history: list[dict[str, str]] = []

class CommentBody(BaseModel):
    month: str
    scope: str
    metric: str
    comment: str = ""

class NpsBody(BaseModel):
    month: str
    expert: str
    value: float
    note: str = ""
    admin_key: str = ""

class DormantConfigBody(BaseModel):
    stages: list[str]
    admin_key: str = ""


def _active_task_profile(profile_id: str, required: bool = True):
    profile_id = str(profile_id or "").strip()
    profile = next((row for row in storage.task_profiles() if row.get("id") == profile_id and row.get("active")), None)
    if required and not profile:
        raise HTTPException(400, "Выберите активный рабочий профиль")
    return profile


def _apply_task_stage_automation(before: dict, values: dict, status_by_id: dict[str, dict]):
    """Apply a configured stage owner while retaining chosen executors."""
    target_status = str(values.get("status") or "")
    if not target_status or target_status == str(before.get("status") or ""):
        return None
    assignee_id = str((status_by_id.get(target_status) or {}).get("auto_assign_profile_id") or "")
    if not assignee_id:
        return None
    assignee = _active_task_profile(assignee_id)
    values["responsible_id"] = assignee["id"]
    executors = values.get("executor_ids")
    if executors is None:
        executors = before.get("executor_ids") or []
    values["executor_ids"] = list(dict.fromkeys([*executors, assignee["id"]]))
    return assignee


def _task_change_events(before: dict, after: dict, profiles: list[dict], projects: list[dict], statuses: list[dict] | None = None):
    names = {str(row.get("id") or ""): str(row.get("role") or row.get("name") or "Сотрудник") for row in profiles}
    project_names = {str(row.get("id") or ""): str(row.get("name") or "Без проекта") for row in projects}
    status_names = {str(row.get("id") or ""): str(row.get("name") or "") for row in statuses or []}
    recurrence_names = {"none": "Не повторяется", "weekly": "Каждую неделю", "monthly": "Каждый месяц"}
    events = []
    if before.get("title") != after.get("title"):
        events.append(f"Переименована: «{after.get('title') or 'Без названия'}»")
    if before.get("project_id") != after.get("project_id"):
        events.append(f"Проект: {project_names.get(str(after.get('project_id') or ''), 'Без проекта')}")
    if before.get("responsible_id") != after.get("responsible_id"):
        events.append(f"Ответственный: {names.get(str(after.get('responsible_id') or ''), 'Не назначен')}")
    if list(before.get("executor_ids") or []) != list(after.get("executor_ids") or []):
        assignees = [names.get(str(value), "Сотрудник") for value in after.get("executor_ids") or []]
        events.append(f"Исполнители: {', '.join(assignees) or 'Не назначены'}")
    if list(before.get("watcher_ids") or []) != list(after.get("watcher_ids") or []):
        watchers = [names.get(str(value), "Сотрудник") for value in after.get("watcher_ids") or []]
        events.append(f"Наблюдатели: {', '.join(watchers) or 'Не назначены'}")
    if before.get("deadline") != after.get("deadline"):
        events.append(f"Срок: {after.get('deadline') or 'без срока'}")
    if before.get("priority") != after.get("priority"):
        events.append(f"Приоритет: {'Высокий' if after.get('priority') == 'high' else 'Обычный'}")
    if before.get("status") != after.get("status"):
        events.append(f"Статус: {status_names.get(after.get('status'), 'В работе')}")
    if before.get("description") != after.get("description"):
        events.append("Обновлено описание")
    if list(before.get("links") or []) != list(after.get("links") or []):
        events.append("Обновлены связанные ссылки")
    if before.get("recurrence") != after.get("recurrence"):
        events.append(f"Повторение: {recurrence_names.get(after.get('recurrence'), 'Не повторяется')}")
    if float(before.get("planned_hours") or 0) != float(after.get("planned_hours") or 0):
        events.append(f"План трудозатрат: {after.get('planned_hours') or 0:g} ч")
    if float(before.get("actual_hours") or 0) != float(after.get("actual_hours") or 0):
        events.append(f"Факт трудозатрат: {after.get('actual_hours') or 0:g} ч")
    if bool(before.get("archived_at")) != bool(after.get("archived_at")):
        events.append("Задача перенесена в архив" if after.get("archived_at") else "Задача возвращена из архива")
    return events

@app.get('/api/team')
async def get_team(): return storage.team()


@app.post("/api/finance/actual-contractor")
async def save_actual_contractor_fact(body: ActualContractorFactBody):
    payload = body.model_dump()
    payload["salesDealId"] = payload["salesDealId"].strip()
    payload["productionDealId"] = payload["productionDealId"].strip()
    payload["contractor"] = payload["contractor"].strip()
    payload["otherContractor"] = payload["otherContractor"].strip()
    payload["factDate"] = payload["factDate"].strip()
    payload["reason"] = payload["reason"].strip()
    if not payload["salesDealId"].isdigit():
        raise HTTPException(400, "Укажите номер сделки отдела продаж")
    if payload["productionDealId"] and not payload["productionDealId"].isdigit():
        raise HTTPException(400, "Номер сделки производства должен состоять из цифр")
    if not payload["contractor"]:
        raise HTTPException(400, "Выберите фактического подрядчика")
    return await submit_actual_contractor_fact(payload)

@app.post('/api/team')
async def add_team(body: TeamBody):
    if settings.admin_key and not secrets.compare_digest(body.admin_key,settings.admin_key):raise HTTPException(403,'Неверный ADMIN_KEY')
    storage.add_team_member(body.role,body.name)
    if body.role == 'manager':
        _invalidate_daily_sales_cache()
    return {'ok':True,'team':storage.team()}

@app.delete('/api/team')
async def del_team(role:str,name:str,admin_key:str=''):
    if settings.admin_key and not secrets.compare_digest(admin_key,settings.admin_key):raise HTTPException(403,'Неверный ADMIN_KEY')
    storage.remove_team_member(role,name)
    if role == 'manager':
        _invalidate_daily_sales_cache()
    return {'ok':True,'team':storage.team()}

@app.put('/api/team/visibility')
async def set_team_visibility(body: TeamVisibilityBody):
    if settings.admin_key and not secrets.compare_digest(body.admin_key,settings.admin_key):
        raise HTTPException(403,'Неверный ADMIN_KEY')
    try:
        storage.set_team_member_hidden(body.month, body.role, body.name, body.hidden)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if body.role == 'manager':
        _invalidate_daily_sales_cache(body.month)
    return {
        'ok': True,
        'team': storage.team_for_month(body.month),
        'team_roster': storage.team(),
        'hidden_team': storage.hidden_team(body.month),
    }


@app.get('/api/key-tasks/team')
async def get_key_task_team():
    return {"ok": True, "members": storage.key_task_team(), "users": await key_task_available_users()}


@app.post('/api/key-tasks/team')
async def add_key_task_team_member(body: KeyTaskMemberBody):
    if settings.admin_key and not secrets.compare_digest(body.admin_key, settings.admin_key):
        raise HTTPException(403, 'Неверный ADMIN_KEY')
    users = await key_task_available_users()
    valid = next((row for row in users if row["id"] == str(body.id)), None)
    if not valid:
        raise HTTPException(400, 'Пользователь не найден среди активных пользователей Bitrix')
    storage.add_key_task_member(valid["id"], valid["name"])
    return {"ok": True, "members": storage.key_task_team()}


@app.delete('/api/key-tasks/team')
async def delete_key_task_team_member(user_id: str, admin_key: str = ''):
    if settings.admin_key and not secrets.compare_digest(admin_key, settings.admin_key):
        raise HTTPException(403, 'Неверный ADMIN_KEY')
    storage.remove_key_task_member(user_id)
    return {"ok": True, "members": storage.key_task_team()}


@app.get('/api/key-tasks')
async def get_key_tasks():
    now = datetime.now(ZoneInfo(settings.timezone))
    workspace = build_task_workspace(
        storage.workspace_tasks(), storage.task_profiles(), storage.task_projects(),
        storage.key_task_team(), now, settings.timezone, storage.task_statuses(),
    )
    await enrich_task_workspace_deal_links(workspace)
    return {
        "ok": True,
        "generated_at": now.isoformat(),
        **workspace,
        "templates": storage.task_templates(),
        "saved_views": storage.task_saved_views(),
    }


@app.post('/api/key-tasks')
async def add_key_task(body: KeyTaskBody):
    active_profiles = {row["id"] for row in storage.task_profiles() if row.get("active")}
    active_projects = {row["id"] for row in storage.task_projects() if not row.get("archived")}
    status_ids = {row["id"] for row in storage.task_statuses()}
    if body.project_id and body.project_id not in active_projects:
        raise HTTPException(400, 'Выберите активный проект')
    if body.status not in status_ids:
        raise HTTPException(400, 'Выберите существующий этап')
    if not str(body.description or '').strip():
        raise HTTPException(400, 'Добавьте описание задачи')
    is_backlog = body.backlog or body.status == "backlog"
    if not is_backlog and not body.deadline:
        raise HTTPException(400, 'Укажите срок или отметьте задачу как бэклог')
    if not body.responsible_id:
        raise HTTPException(400, 'Выберите ответственного')
    if body.responsible_id and body.responsible_id not in active_profiles:
        raise HTTPException(400, 'Выберите активный рабочий профиль')
    if any(value not in active_profiles for value in body.executor_ids):
        raise HTTPException(400, 'У одного из исполнителей нет активного рабочего профиля')
    if any(value not in active_profiles for value in body.watcher_ids):
        raise HTTPException(400, 'У одного из наблюдателей нет активного рабочего профиля')
    author = _active_task_profile(body.created_by_profile_id, required=bool(body.created_by_profile_id))
    try:
        task = storage.add_workspace_task(body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    storage.add_task_activity(task["id"], "Задача создана", (author or {}).get("id", ""), (author or {}).get("name", "Команда"), "created")
    await broadcast({"type": "key-tasks"})
    return {"ok": True, "task": task}


@app.patch('/api/key-tasks/{task_id}')
async def patch_key_task(task_id: str, body: KeyTaskPatchBody):
    values = body.model_dump(exclude_none=True)
    changed_by_profile_id = str(values.pop("changed_by_profile_id", "") or "")
    active_profiles = {row["id"] for row in storage.task_profiles() if row.get("active")}
    active_projects = {row["id"] for row in storage.task_projects() if not row.get("archived")}
    statuses = storage.task_statuses()
    status_by_id = {row["id"]: row for row in statuses}
    if values.get("project_id") and values["project_id"] not in active_projects:
        raise HTTPException(400, 'Выберите активный проект')
    if values.get("status") and values["status"] not in status_by_id:
        raise HTTPException(400, 'Выберите существующий этап')
    if values.get("responsible_id") and values["responsible_id"] not in active_profiles:
        raise HTTPException(400, 'Выберите активный рабочий профиль')
    if any(value not in active_profiles for value in values.get("executor_ids") or []):
        raise HTTPException(400, 'У одного из исполнителей нет активного рабочего профиля')
    if any(value not in active_profiles for value in values.get("watcher_ids") or []):
        raise HTTPException(400, 'У одного из наблюдателей нет активного рабочего профиля')
    before = storage.workspace_task(task_id)
    if not before:
        raise HTTPException(404, 'Задача не найдена')
    author = _active_task_profile(changed_by_profile_id, required=bool(changed_by_profile_id))
    auto_assignee = _apply_task_stage_automation(before, values, status_by_id)
    try:
        task = storage.update_workspace_task(task_id, values)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not task:
        raise HTTPException(404, 'Задача не найдена')
    for text in _task_change_events(before, task, storage.task_profiles(), storage.task_projects(), statuses):
        storage.add_task_activity(task_id, text, (author or {}).get("id", ""), (author or {}).get("name", "Команда"))
    if auto_assignee:
        storage.add_task_activity(task_id, f"Автодействие этапа: ответственным назначен {auto_assignee.get('role') or auto_assignee.get('name')}", (author or {}).get("id", ""), (author or {}).get("name", "Команда"), "automation")
    next_task = None
    if before.get("status") != "done" and task.get("status") == "done":
        next_task = storage.create_next_recurrence_task(task_id)
        if next_task:
            storage.add_task_activity(task_id, f"Создан следующий экземпляр со сроком {next_task['deadline']}", (author or {}).get("id", ""), (author or {}).get("name", "Команда"), "recurrence")
            storage.add_task_activity(next_task["id"], f"Создана повторяющаяся задача из «{task['title']}»", (author or {}).get("id", ""), (author or {}).get("name", "Команда"), "created")
    await broadcast({"type": "key-tasks"})
    return {"ok": True, "task": task, "next_task": next_task}


@app.post('/api/key-tasks/bulk')
async def bulk_update_key_tasks(body: KeyTaskBulkBody):
    task_ids = list(dict.fromkeys(str(value or "").strip() for value in body.task_ids if str(value or "").strip()))
    if not task_ids or len(task_ids) > 100:
        raise HTTPException(400, 'Выберите от 1 до 100 задач')
    if body.status == 'done':
        raise HTTPException(400, 'Завершайте задачи по одной: для каждой требуется фактическое время')
    if not any(value is not None and value != "" for value in (body.status, body.deadline, body.responsible_id, body.add_executor_id)):
        raise HTTPException(400, 'Выберите хотя бы одно массовое изменение')
    active_profiles = {row["id"] for row in storage.task_profiles() if row.get("active")}
    statuses = storage.task_statuses()
    status_by_id = {row["id"]: row for row in statuses}
    if body.status and body.status not in status_by_id:
        raise HTTPException(400, 'Выберите существующий этап')
    if body.responsible_id and body.responsible_id not in active_profiles:
        raise HTTPException(400, 'Выберите активного ответственного')
    if body.add_executor_id and body.add_executor_id not in active_profiles:
        raise HTTPException(400, 'Выберите активного исполнителя')
    if body.deadline:
        try:
            datetime.strptime(body.deadline, '%Y-%m-%d')
        except ValueError as exc:
            raise HTTPException(400, 'Срок должен быть в формате YYYY-MM-DD') from exc
    if body.status:
        auto_profile_id = str((status_by_id.get(body.status) or {}).get('auto_assign_profile_id') or '')
        if auto_profile_id:
            _active_task_profile(auto_profile_id)
    before_rows = [storage.workspace_task(task_id) for task_id in task_ids]
    if any(row is None for row in before_rows):
        raise HTTPException(404, 'Одна из задач не найдена')
    if any(row.get('archived') for row in before_rows):
        raise HTTPException(400, 'Архивные задачи нельзя менять массово')
    author = _active_task_profile(body.changed_by_profile_id, required=bool(body.changed_by_profile_id))
    changed = []
    for before in before_rows:
        values = {}
        if body.status:
            values['status'] = body.status
            values['backlog'] = body.status == 'backlog'
        if body.deadline:
            values['deadline'] = body.deadline
        if body.responsible_id:
            values['responsible_id'] = body.responsible_id
        if body.add_executor_id:
            values['executor_ids'] = list(dict.fromkeys([*(before.get('executor_ids') or []), body.add_executor_id]))
        auto_assignee = _apply_task_stage_automation(before, values, status_by_id)
        try:
            task = storage.update_workspace_task(before['id'], values)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        for text in _task_change_events(before, task, storage.task_profiles(), storage.task_projects(), statuses):
            storage.add_task_activity(task['id'], text, (author or {}).get('id', ''), (author or {}).get('name', 'Команда'))
        storage.add_task_activity(task['id'], 'Массовое изменение', (author or {}).get('id', ''), (author or {}).get('name', 'Команда'), 'bulk')
        if auto_assignee:
            storage.add_task_activity(task['id'], f"Автодействие этапа: ответственным назначен {auto_assignee.get('role') or auto_assignee.get('name')}", (author or {}).get('id', ''), (author or {}).get('name', 'Команда'), 'automation')
        changed.append(task)
    await broadcast({"type": "key-tasks"})
    return {"ok": True, "tasks": changed}


@app.get('/api/key-tasks/{task_id}/activity')
async def get_key_task_activity(task_id: str):
    if not storage.workspace_task(task_id):
        raise HTTPException(404, 'Задача не найдена')
    return {
        "ok": True,
        "comments": sorted(storage.task_comments(task_id), key=lambda row: row.get("created_at") or "", reverse=True),
        "activity": sorted(storage.task_activity(task_id), key=lambda row: row.get("created_at") or "", reverse=True),
    }


@app.post('/api/key-tasks/{task_id}/comments')
async def add_key_task_comment(task_id: str, body: TaskCommentBody):
    if not storage.workspace_task(task_id):
        raise HTTPException(404, 'Задача не найдена')
    author = _active_task_profile(body.author_profile_id)
    try:
        comment = storage.add_task_comment(task_id, body.text, author["id"], author["name"])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    storage.add_task_activity(task_id, "Добавлен комментарий", author["id"], author["name"], "comment")
    await broadcast({"type": "key-tasks"})
    return {"ok": True, "comment": comment}


@app.delete('/api/key-tasks/{task_id}')
async def delete_key_task(task_id: str):
    if not storage.remove_manual_key_task(task_id):
        raise HTTPException(404, 'Задача не найдена')
    await broadcast({"type": "key-tasks"})
    return {"ok": True}


@app.post('/api/key-tasks/profiles')
async def add_task_profile(body: TaskProfileBody):
    try:
        profile = storage.add_task_profile(body.name, body.role)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    await broadcast({"type": "key-tasks"})
    return {"ok": True, "profile": profile}


@app.patch('/api/key-tasks/profiles/{profile_id}')
async def patch_task_profile(profile_id: str, body: TaskProfilePatchBody):
    try:
        profile = storage.update_task_profile(profile_id, body.name, body.role)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not profile:
        raise HTTPException(404, 'Сотрудник не найден')
    await broadcast({"type": "key-tasks"})
    return {"ok": True, "profile": profile}


@app.delete('/api/key-tasks/profiles/{profile_id}')
async def delete_task_profile(profile_id: str):
    profile = storage.deactivate_task_profile(profile_id)
    if not profile:
        raise HTTPException(404, 'Сотрудник не найден')
    await broadcast({"type": "key-tasks"})
    return {"ok": True, "profile": profile}


@app.post('/api/key-tasks/projects')
async def add_task_project(body: TaskProjectBody):
    try:
        project = storage.add_task_project(body.name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    await broadcast({"type": "key-tasks"})
    return {"ok": True, "project": project}


@app.patch('/api/key-tasks/projects/{project_id}')
async def patch_task_project(project_id: str, body: TaskProjectPatchBody):
    project = storage.archive_task_project(project_id, body.archived)
    if not project:
        raise HTTPException(404, 'Проект не найден')
    await broadcast({"type": "key-tasks"})
    return {"ok": True, "project": project}


@app.post('/api/key-tasks/statuses')
async def add_task_status(body: TaskStatusBody):
    try:
        status = storage.add_task_status(body.name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    await broadcast({"type": "key-tasks"})
    return {"ok": True, "status": status}


@app.patch('/api/key-tasks/statuses/{status_id}')
async def patch_task_status(status_id: str, body: TaskStatusPatchBody):
    values = body.model_dump(exclude_none=True)
    assignee_id = values.get("auto_assign_profile_id")
    if assignee_id:
        _active_task_profile(assignee_id)
    try:
        status = storage.update_task_status(status_id, **values)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not status:
        raise HTTPException(404, 'Этап не найден')
    await broadcast({"type": "key-tasks"})
    return {"ok": True, "status": status}


@app.delete('/api/key-tasks/statuses/{status_id}')
async def delete_task_status(status_id: str, body: TaskStatusDeleteBody):
    try:
        status = storage.remove_task_status(status_id, body.move_to_status_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not status:
        raise HTTPException(404, 'Этап не найден')
    await broadcast({"type": "key-tasks"})
    return {"ok": True}


@app.get('/api/key-tasks/templates')
async def get_task_templates():
    return {"ok": True, "templates": storage.task_templates()}


@app.post('/api/key-tasks/templates')
async def add_task_template(body: TaskTemplateBody):
    try:
        template = storage.add_task_template(body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    await broadcast({"type": "key-tasks"})
    return {"ok": True, "template": template}


@app.delete('/api/key-tasks/templates/{template_id}')
async def delete_task_template(template_id: str):
    if not storage.remove_task_template(template_id):
        raise HTTPException(404, 'Шаблон не найден')
    await broadcast({"type": "key-tasks"})
    return {"ok": True}


@app.post('/api/key-tasks/views')
async def add_task_saved_view(body: TaskSavedViewBody):
    _active_task_profile(body.profile_id)
    try:
        view = storage.add_task_saved_view(body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    await broadcast({"type": "key-tasks"})
    return {"ok": True, "view": view}


@app.delete('/api/key-tasks/views/{view_id}')
async def delete_task_saved_view(view_id: str, profile_id: str):
    if not storage.remove_task_saved_view(view_id, profile_id):
        raise HTTPException(404, 'Представление не найдено')
    await broadcast({"type": "key-tasks"})
    return {"ok": True}


async def _dashboard_chat_context(month: str, period: str):
    """Only approved, compact operational facts are sent to the AI gateway."""
    key = (month, period, "", "")
    snapshot = cache.get(key) or {}
    details = detail_cache.get(key) or {}
    sales = snapshot.get("sales") or {}
    production = snapshot.get("production") or {}
    production_rows = (details.get("production") or {})
    active = list(production_rows.get("active") or [])[:80]
    stuck = []
    for row in active:
        reasons = row.get("stuck_reasons") or []
        if not reasons:
            continue
        deal_id = str(row.get("id") or "")
        stuck.append({
            "id": deal_id,
            "title": str(row.get("title") or ""),
            "stage": str(row.get("stage") or ""),
            "reason": reasons,
            "expected_close": str(row.get("expected_close") or ""),
            "amount": float(row.get("amount") or 0),
            "expert": str(row.get("expert") or ""),
            "url": f"{client.portal}/crm/deal/details/{deal_id}/" if deal_id else "",
        })
    team = storage.key_task_team()
    task_cache_key = _key_task_cache_key(team)
    tasks = key_task_cache.get(task_cache_key) or {}
    communications = await load_sales_communication_gaps()
    return {
        "period": {"month": month, "kind": period},
        "sales": {
            "total": ((sales.get("overall") or {}).get("total") or {}).get("metrics") or {},
            "stages": sales.get("stages") or [],
        },
        "production": {
            "kpi": production.get("kpi") or {},
            "active_stuck_with_reason": stuck,
        },
        "key_tasks": {
            "generated_at": tasks.get("generated_at") or "",
            "people": tasks.get("people") or [],
        },
        "communications": communications,
        "scope_note": "Это read-only агрегаты, компактный список активных сделок и проверка звонков по активным компаниям продаж. Если данных нет в контексте, нужно сказать об этом, а не предполагать.",
    }


@app.post('/api/dashboard-chat')
async def dashboard_chat(body: DashboardChatBody):
    question = str(body.question or "").strip()
    if not question:
        raise HTTPException(400, 'Напишите вопрос')
    if len(question) > 900:
        raise HTTPException(400, 'Вопрос слишком длинный — до 900 символов')
    if not settings.assistant_chat_url or not settings.dashboard_chat_token:
        return JSONResponse({"ok": False, "error": "Защищённый AI-шлюз ещё не подключён"}, status_code=503)
    target = urlparse(settings.assistant_chat_url)
    if target.scheme != "https" or not target.netloc:
        return JSONResponse({"ok": False, "error": "Некорректный адрес AI-шлюза"}, status_code=503)
    month = body.month or current_month()
    history = []
    for item in body.history[-6:]:
        role = str(item.get("role") or "")
        text = str(item.get("content") or "").strip()
        if role in {"user", "assistant"} and text:
            history.append({"role": role, "content": text[:1400]})
    payload = {"question": question, "history": history, "context": await _dashboard_chat_context(month, body.period)}
    try:
        async with httpx.AsyncClient(timeout=45.0, follow_redirects=False) as session:
            response = await session.post(
                f"{settings.assistant_chat_url.rstrip('/')}/api/dashboard-chat",
                headers={"Authorization": f"Bearer {settings.dashboard_chat_token}", "Content-Type": "application/json"},
                json=payload,
            )
        data = response.json()
    except (httpx.HTTPError, ValueError):
        return JSONResponse({"ok": False, "error": "AI-шлюз временно недоступен"}, status_code=503)
    if response.status_code != 200 or not data.get("ok"):
        return JSONResponse({"ok": False, "error": str(data.get("error") or "Не удалось получить ответ AI")}, status_code=503)
    return {"ok": True, "answer": data.get("answer") or "", "facts": data.get("facts") or [], "recommendations": data.get("recommendations") or [], "links": data.get("links") or []}

@app.put('/api/comment')
async def save_comment(body: CommentBody):
    storage.set_comment(body.month,body.scope,body.metric,body.comment);return {'ok':True,'comments':storage.comments(body.month)}

@app.put('/api/nps')
async def save_nps(body: NpsBody):
    if settings.admin_key and not secrets.compare_digest(body.admin_key,settings.admin_key):raise HTTPException(403,'Неверный ADMIN_KEY')
    if body.value<0 or body.value>10:raise HTTPException(400,'NPS должен быть от 0 до 10')
    storage.add_manual_nps(body.month,body.expert,body.value,body.note)
    return {'ok':True,'manual_nps':storage.manual_nps(body.month)}

@app.delete('/api/nps')
async def delete_nps(month:str, entry_id:str, admin_key:str=''):
    if settings.admin_key and not secrets.compare_digest(admin_key,settings.admin_key):raise HTTPException(403,'Неверный ADMIN_KEY')
    storage.delete_manual_nps(month, entry_id)
    return {'ok':True,'manual_nps':storage.manual_nps(month)}

@app.put('/api/dormant-config')
async def save_dormant_config(body: DormantConfigBody):
    if settings.admin_key and not secrets.compare_digest(body.admin_key,settings.admin_key):raise HTTPException(403,'Неверный ADMIN_KEY')
    storage.set_setting('dormant_stages',json.dumps(body.stages,ensure_ascii=False));return {'ok':True,'stages':body.stages}


class TrafficConfigBody(BaseModel):
    assignments: dict[str, str]
    admin_key: str = ""

@app.get('/api/traffic-config')
async def get_traffic_config():
    value=storage.get_setting('sales_source_overrides',{})
    if not isinstance(value,dict): value={}
    return {'ok':True,'assignments':value}

@app.put('/api/traffic-config')
async def save_traffic_config(body: TrafficConfigBody):
    if settings.admin_key and not secrets.compare_digest(body.admin_key,settings.admin_key):
        raise HTTPException(403,'Неверный ADMIN_KEY')
    allowed={'Холодные продажи','Входящий трафик продажи','Повторные продажи по базе','Прочее','__ignore__'}
    cleaned={}
    for source,group in (body.assignments or {}).items():
        source=str(source or '').strip()
        group=str(group or '').strip()
        if not source or not group:
            continue
        if group not in allowed:
            raise HTTPException(400,f'Некорректная группа для источника {source}')
        cleaned[source]=group
    storage.set_setting('sales_source_overrides',cleaned)
    for k in list(cache_time):
        cache_time[k]=0
    schedule_snapshot(current_month(),'month',force=True)
    await broadcast({'type':'traffic-config'})
    return {'ok':True,'assignments':cleaned}

@app.get('/api/dynamics')
async def dynamics(month:str='',months:int=6):
    month=month or current_month();months=max(3,min(int(months),12));key=(month,months)
    if key in trend_cache and time.monotonic()-trend_cache_time.get(key,0)<600:return {'ok':True,'rows':trend_cache[key]}
    rows=await build_trends_light(client,month,months,settings.timezone)
    trend_cache[key]=rows;trend_cache_time[key]=time.monotonic();return {'ok':True,'rows':rows}

class PlanBody(BaseModel):
    month: str
    scope: str
    context_type: str = "overall"
    context_key: str = ""
    values: dict[str, float]
    admin_key: str = ""


class TelegramReportTestBody(BaseModel):
    chat_id: str = ""
    admin_key: str = ""
    photos_only: bool = False
    report_date: str = ""
    sales_only: bool = False
    latest_private_chat: bool = False
    weekly: bool = False


class TelegramReportScheduleBody(BaseModel):
    chat_id: str
    admin_key: str = ""
    enabled: bool = True
    weekly_enabled: bool = False


class WeeklyReportPreviewBody(BaseModel):
    admin_key: str = ""
    week_start: str = ""


@app.get("/api/plans")
async def plans(month: str = ""):
    month=month or current_month()
    return {"month":month,"rows":storage.get_plans(month),"dict":storage.plan_dict(month)}


@app.put("/api/plans")
async def save_plans(body: PlanBody):
    if settings.admin_key and not secrets.compare_digest(body.admin_key, settings.admin_key):
        raise HTTPException(403,"Неверный ADMIN_KEY")
    if body.scope not in {"sales","production"}:
        raise HTTPException(400,"Некорректный scope")
    storage.set_plans(body.month,body.scope,body.context_type,body.context_key,body.values)
    await broadcast({"type":"plans","month":body.month})
    return {"ok":True,"dict":storage.plan_dict(body.month)}


@app.post("/api/refresh")
async def manual_refresh(admin_key: str = ""):
    if settings.admin_key and not secrets.compare_digest(admin_key, settings.admin_key):
        raise HTTPException(403,"Неверный ADMIN_KEY")
    refresh_trigger.set()
    return {"ok":True}


async def deliver_telegram_reports(
    chat_id: str,
    *,
    photos_only: bool = False,
    report_at: datetime | None = None,
    sales_only: bool = False,
) -> dict:
    """Send source-backed texts and two compact dashboard report blocks."""
    now = datetime.now(ZoneInfo(settings.timezone))
    report_at = report_at or now
    month = report_at.strftime("%Y-%m")
    try:
        key = (month, "month", "", "")
        # Render starts an asynchronous CRM refresh after each deploy.  A
        # report must never wait behind that potentially slow request: warm
        # the last persisted dashboard snapshot and refresh CRM in background.
        source_snapshot = cache.get(key)
        if source_snapshot is None:
            await warm_snapshot_from_storage(month, "month")
            source_snapshot = cache.get(key)
        if source_snapshot is None:
            schedule_snapshot(month, "month", force=False)
            raise ReportDeliveryError(
                "Данные дашборда ещё загружаются из Bitrix24; повторите отправку через минуту"
            )
        schedule_snapshot(month, "month", force=True)
        snapshot = await operational_snapshot(source_snapshot, detail_cache.get(key, {}), month)
        capture_finance, capture_report = await asyncio.gather(
            # A scheduled message is a financial record: do not reuse a
            # browser response cached immediately before the send time.
            load_daily_sales_finance(report_at.date().isoformat(), force=True),
            load_daily_sales(report_at.date().isoformat(), force=True),
        )
        if not photos_only:
            snapshot = {
                **snapshot,
                "daily_sales": {"clean_revenue": capture_finance["clean_revenue"]},
                "clean_revenue": capture_finance["month_clean_revenue"],
            }
            texts = build_daily_report_texts(snapshot, report_at)
        else:
            texts = DailyReportTexts(sales="", experts="")
        async with telegram_bi_capture_lock:
            try:
                image_paths = await asyncio.wait_for(
                    capture_dashboard_daily_reports(
                        dashboard_url=settings.dashboard_public_url,
                        access_cookie=session_token(FULL_ACCESS),
                        legacy_access_cookie=auth_hash() if settings.view_password else "",
                        report_date=report_at.date().isoformat(),
                        report=capture_report,
                        finance=capture_finance,
                        leads_output_path=settings.data_dir / f"daily-leads-{report_at.date().isoformat()}.png",
                        calls_output_path=settings.data_dir / f"daily-calls-{report_at.date().isoformat()}.png",
                    ),
                    timeout=240,
                )
            except asyncio.TimeoutError as exc:
                raise ReportDeliveryError("Дашборд не отдал два снимка за 3 минуты") from exc
        await send_telegram_reports(
            token=settings.telegram_bot_token,
            chat_id=chat_id,
            texts=texts,
            image_paths=image_paths,
            include_texts=not photos_only,
            include_experts=not sales_only,
        )
    except ReportDeliveryError as exc:
        raise
    return {"ok": True, "month": month, "report": "dashboard-daily"}


async def prepare_weekly_telegram_report(week_start: str) -> tuple[WeeklyReportText, tuple[Path, Path], dict]:
    """Assemble a verified Monday–Friday report without sending it anywhere."""
    monday, friday = weekly_period(week_start)
    roster = storage.team_for_month(monday.strftime("%Y-%m"))["managers"]
    snapshots_task = _weekly_dashboard_snapshots(monday.isoformat())
    crm_task = build_weekly_sales_report(client, monday.isoformat(), settings.timezone, roster)
    finance_task = load_weekly_sales_finance(monday.isoformat())
    snapshots, report, finance = await asyncio.gather(snapshots_task, crm_task, finance_task)
    metrics = weekly_dashboard_sales_metrics(snapshots, monday.isoformat())
    month_clean_revenue = finance.get("month_clean_revenue") or {}
    if month_clean_revenue.get("status") not in {"online", "stale"}:
        raise ReportDeliveryError("Чистая выручка для факта недельного плана недоступна")
    monthly_plan = finance.get("sales_plan_amount")
    if monthly_plan is None:
        raise ReportDeliveryError("Не задан месячный план продаж для еженедельного отчёта")
    text = build_weekly_report_text(
        week_start=monday.isoformat(),
        sales_amount=metrics["sales_amount"],
        weekly_plan=metrics["weekly_plan"],
        sales_count=metrics["sales_count"],
        month_clean_revenue=month_clean_revenue.get("value"),
        monthly_sales_plan=monthly_plan,
    )
    image_paths = render_dashboard_weekly_reports(
        week_start=monday.isoformat(),
        report=report,
        sales_amount=metrics["sales_amount"],
        weekly_plan=metrics["weekly_plan"],
        sales_count=metrics["sales_count"],
        month_clean_revenue=month_clean_revenue.get("value"),
        monthly_sales_plan=monthly_plan,
        leads_output_path=settings.data_dir / f"weekly-leads-{monday.isoformat()}-{friday.isoformat()}.png",
        calls_output_path=settings.data_dir / f"weekly-calls-{monday.isoformat()}-{friday.isoformat()}.png",
    )
    return text, image_paths, {"metrics": metrics, "finance": finance, "report": report}


async def deliver_weekly_telegram_report(chat_id: str, week_start: str) -> dict:
    """Send the weekly report only after every required source was verified."""
    text, image_paths, context = await prepare_weekly_telegram_report(week_start)
    await send_telegram_weekly_report(
        token=settings.telegram_bot_token,
        chat_id=chat_id,
        text=text,
        image_paths=image_paths,
    )
    return {"ok": True, "report": "dashboard-weekly", **context["metrics"]}


async def latest_telegram_private_chat_id() -> str:
    """Return the latest private conversation that explicitly contacted the bot."""
    if not settings.telegram_bot_token:
        raise ReportDeliveryError("Не задан TELEGRAM_BOT_TOKEN")
    try:
        async with httpx.AsyncClient(timeout=20.0) as session:
            response = await session.get(
                f"https://api.telegram.org/bot{settings.telegram_bot_token}/getUpdates",
                params={"limit": 100, "timeout": 0},
            )
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ReportDeliveryError("Не удалось получить личный чат Telegram для проверки") from exc
    if response.status_code != 200 or not payload.get("ok"):
        raise ReportDeliveryError("Не удалось получить личный чат Telegram для проверки")
    for update in reversed(payload.get("result") or []):
        message = update.get("message") or update.get("edited_message") or {}
        chat = message.get("chat") if isinstance(message, dict) else {}
        chat_id = str((chat or {}).get("id") or "").strip()
        if (chat or {}).get("type") == "private" and re.fullmatch(r"-?\d{4,20}", chat_id):
            return chat_id
    raise ReportDeliveryError("Бот ещё не получил сообщение из личного чата для проверки")


@app.get("/api/reports/schedule")
async def telegram_report_schedule():
    config = storage.get_setting("telegram_report_schedule", {})
    if not isinstance(config, dict):
        config = {}
    return {
        "enabled": bool(config.get("enabled")),
        "configured": bool(config.get("chat_id")),
        "last_sent_date": config.get("last_sent_date", ""),
        "last_error": config.get("last_error", ""),
        "weekly_enabled": bool(config.get("weekly_enabled")),
        "last_weekly_sent_week": config.get("last_weekly_sent_week", ""),
        "last_weekly_error": config.get("last_weekly_error", ""),
        # The schedule itself is the single source of truth for delivery.
        # This avoids a stale deployment environment flag silently stopping
        # an enabled channel report.
        "paused": False,
        "timezone": settings.timezone,
        "schedule": "Пн–Чт 18:00; в пятницу ежедневный и еженедельный отчёты в 17:00 при включённой настройке",
    }


@app.put("/api/reports/schedule")
async def save_telegram_report_schedule(body: TelegramReportScheduleBody):
    if settings.admin_key and not secrets.compare_digest(body.admin_key, settings.admin_key):
        raise HTTPException(403, "Неверный ADMIN_KEY")
    chat_id = body.chat_id.strip()
    if not re.fullmatch(r"-?\d{4,20}", chat_id):
        raise HTTPException(400, "Некорректный Telegram chat_id")
    storage.set_setting("telegram_report_schedule", {
        "chat_id": chat_id,
        "enabled": body.enabled,
        "last_sent_date": "",
        "last_error": "",
        "weekly_enabled": body.weekly_enabled,
        "last_weekly_sent_week": "",
        "last_weekly_error": "",
    })
    return await telegram_report_schedule()


@app.post("/api/reports/test-send")
async def send_test_telegram_reports(body: TelegramReportTestBody):
    """Send verified current or explicitly dated reports with dashboard images."""
    if settings.admin_key and not secrets.compare_digest(body.admin_key, settings.admin_key):
        raise HTTPException(403, "Неверный ADMIN_KEY")
    try:
        chat_id = body.chat_id.strip()
        if body.latest_private_chat:
            chat_id = await latest_telegram_private_chat_id()
        elif not chat_id:
            schedule = storage.get_setting("telegram_report_schedule", {})
            chat_id = str(schedule.get("chat_id") or "").strip() if isinstance(schedule, dict) else ""
        if not re.fullmatch(r"-?\d{4,20}", chat_id):
            raise HTTPException(503, "Канал для Telegram-отчёта не настроен")
        report_at = None
        if body.report_date:
            try:
                parsed_date = datetime.strptime(body.report_date, "%Y-%m-%d").date()
            except ValueError as exc:
                raise HTTPException(400, "Дата отчёта должна быть в формате ГГГГ-ММ-ДД") from exc
            report_at = datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=ZoneInfo(settings.timezone))
        if body.weekly:
            selected_date = report_at.date() if report_at else datetime.now(ZoneInfo(settings.timezone)).date()
            return await deliver_weekly_telegram_report(chat_id, weekly_report_monday(selected_date).isoformat())
        return await deliver_telegram_reports(
            chat_id,
            photos_only=body.photos_only,
            report_at=report_at,
            sales_only=body.sales_only,
        )
    except ReportDeliveryError as exc:
        logger.warning("Telegram report delivery failed: %s", exc)
        raise HTTPException(503, str(exc)) from exc
    except Exception as exc:
        # This protected test endpoint otherwise turns an actionable failure
        # into a bare 500 response.  Do not expose credentials, URLs or raw
        # exception text; the exception class is enough to diagnose it.
        raise HTTPException(500, f"Внутренняя ошибка отправки: {type(exc).__name__}") from exc


@app.post("/api/reports/capture-preview")
async def capture_telegram_report_preview(body: TelegramReportTestBody):
    """Create dashboard images for review without sending anything to Telegram."""
    if settings.admin_key and not secrets.compare_digest(body.admin_key, settings.admin_key):
        raise HTTPException(403, "Неверный ADMIN_KEY")
    try:
        report_date = datetime.now(ZoneInfo(settings.timezone)).date()
        if body.report_date:
            report_date = datetime.strptime(body.report_date, "%Y-%m-%d").date()
        capture_finance, capture_report = await asyncio.gather(
            load_daily_sales_finance(report_date.isoformat()),
            load_daily_sales(report_date.isoformat()),
        )
        async with telegram_bi_capture_lock:
            await asyncio.wait_for(
                capture_dashboard_daily_reports(
                    dashboard_url=settings.dashboard_public_url,
                    access_cookie=session_token(FULL_ACCESS),
                    legacy_access_cookie=auth_hash() if settings.view_password else "",
                    report_date=report_date.isoformat(),
                    report=capture_report,
                    finance=capture_finance,
                    leads_output_path=settings.data_dir / f"daily-leads-{report_date.isoformat()}.png",
                    calls_output_path=settings.data_dir / f"daily-calls-{report_date.isoformat()}.png",
                ),
                timeout=240,
            )
        return {"ok": True, "report_date": report_date.isoformat()}
    except ValueError as exc:
        raise HTTPException(400, "Дата отчёта должна быть в формате ГГГГ-ММ-ДД") from exc
    except asyncio.TimeoutError as exc:
        raise HTTPException(503, "Дашборд не отдал два снимка за 3 минуты") from exc
    except ReportDeliveryError as exc:
        raise HTTPException(503, str(exc)) from exc


@app.get("/api/reports/capture-preview/{report_date}/{tab}")
async def get_telegram_report_preview(report_date: str, tab: str, admin_key: str = ""):
    """Return one locally generated preview image to the authenticated reviewer."""
    if settings.admin_key and not secrets.compare_digest(admin_key, settings.admin_key):
        raise HTTPException(403, "Неверный ADMIN_KEY")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", report_date) or tab not in {"leads", "calls"}:
        raise HTTPException(400, "Некорректный запрос снимка")
    image_path = settings.data_dir / f"daily-{tab}-{report_date}.png"
    if not image_path.is_file():
        raise HTTPException(404, "Снимок ещё не сформирован")
    return FileResponse(image_path, media_type="image/png", filename=image_path.name)


@app.post("/api/reports/weekly-preview")
async def capture_weekly_telegram_report_preview(body: WeeklyReportPreviewBody):
    """Create a Monday–Friday preview without publishing it to Telegram."""
    if settings.admin_key and not secrets.compare_digest(body.admin_key, settings.admin_key):
        raise HTTPException(403, "Неверный ADMIN_KEY")
    try:
        requested = body.week_start or (datetime.now(ZoneInfo(settings.timezone)).date() - timedelta(days=7)).isoformat()
        monday, friday = weekly_period(requested)
        text, _image_paths, context = await prepare_weekly_telegram_report(monday.isoformat())
        return {
            "ok": True,
            "week_start": monday.isoformat(),
            "week_end": friday.isoformat(),
            "text": text.sales,
            "metrics": context["metrics"],
        }
    except ValueError as exc:
        raise HTTPException(400, "Дата начала недели должна быть понедельником в формате ГГГГ-ММ-ДД") from exc
    except ReportDeliveryError as exc:
        raise HTTPException(503, str(exc)) from exc


@app.get("/api/reports/weekly-preview/{week_start}/{tab}")
async def get_weekly_telegram_report_preview(week_start: str, tab: str, admin_key: str = ""):
    """Return a weekly preview image after it has been generated."""
    if settings.admin_key and not secrets.compare_digest(admin_key, settings.admin_key):
        raise HTTPException(403, "Неверный ADMIN_KEY")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", week_start) or tab not in {"leads", "calls"}:
        raise HTTPException(400, "Некорректный запрос снимка")
    try:
        monday, friday = weekly_period(week_start)
    except ValueError as exc:
        raise HTTPException(400, "Дата начала недели должна быть понедельником") from exc
    image_path = settings.data_dir / f"weekly-{tab}-{monday.isoformat()}-{friday.isoformat()}.png"
    if not image_path.is_file():
        raise HTTPException(404, "Снимок ещё не сформирован")
    return FileResponse(image_path, media_type="image/png", filename=image_path.name)


@app.post("/api/bitrix/event")
async def bitrix_event(request: Request, token: str = ""):
    if settings.event_token and not secrets.compare_digest(token, settings.event_token):
        raise HTTPException(403,"Неверный token")
    raw=(await request.body()).decode("utf-8",errors="replace")
    form=parse_qs(raw)
    event=(form.get("event") or [""])[0]
    entity_id=(form.get("data[FIELDS][ID]") or form.get("data[ID]") or [""])[0]
    # Инвалидируем только текущий месяц. Bitrix получает ответ сразу.
    m=current_month()
    for k in list(cache_time):
        if k[0]==m:
            cache_time[k]=0
    refresh_trigger.set()
    return {"ok":True,"event":event,"entity_id":entity_id}


@app.get("/events")
async def events():
    async def gen():
        q=asyncio.Queue(maxsize=50)
        subscribers.add(q)
        try:
            yield "event: hello\ndata: {}\n\n"
            while True:
                try:
                    item=await asyncio.wait_for(q.get(),timeout=20)
                    yield f"event: update\ndata: {json.dumps(item,ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield "event: ping\ndata: {}\n\n"
        finally:
            subscribers.discard(q)
    return StreamingResponse(gen(),media_type="text/event-stream",headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})
