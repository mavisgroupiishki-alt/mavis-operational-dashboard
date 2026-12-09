"""Confirmed requests for signed act scans from the Acts project.

The module intentionally separates a read-only preview from the only write
operation.  The latter rechecks every Bitrix fact immediately before creating
an outgoing CRM e-mail activity.
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from typing import Any, Mapping

import httpx
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from .acts_experts import ACTS_PROJECT_ID, linked_deal_id, valid_month
from .settings import settings

AUDIT_KEY = "acts_scan_request_audit_v1"
PENDING_MARKER = "[MAVIS_DASHBOARD_SCAN_REQUEST_PENDING]"
SENT_MARKER = "[MAVIS_DASHBOARD_SCAN_REQUEST_SENT]"
SUBJECT = "Акт выполненных работ"
BODY = (
    "Добрый день! Мы очень очень просим прислать вам скан/фото подписанного с вашей стороны "
    "акта выполненных работ, мы прикрепили вам его ниже во вложении.\n\n"
    "Бухгалтерия закрывает месяц и просит нас собрать акты как можно быстрее, будем вам очень "
    "благодарны, если ответным письмом отправите скан/фото!"
)
MAX_BODY_LENGTH = 4000
EXCLUDED_STAGES = {"скан есть", "архив", "новая", "сделано", "оплачено"}
MAX_SEND = 50
_send_lock = asyncio.Lock()


def clean(value: object) -> str:
    return " ".join(str(value or "").split())


def normalized(value: object) -> str:
    return clean(value).lower().replace("ё", "е")


def task_value(task: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in task and task.get(key) not in (None, ""):
            return task.get(key)
    return ""


def task_id(task: Mapping[str, Any]) -> str:
    return str(task_value(task, "ID", "id") or "").strip()


def creator_id(task: Mapping[str, Any]) -> str:
    return str(task_value(task, "CREATED_BY", "createdBy", "created_by") or "").strip()


def created_date(task: Mapping[str, Any]) -> str:
    return str(task_value(task, "CREATED_DATE", "createdDate", "created_date") or "")


def stage_id(task: Mapping[str, Any]) -> str:
    return str(task_value(task, "STAGE_ID", "stageId", "stage_id") or "0")


def title(task: Mapping[str, Any]) -> str:
    return clean(task_value(task, "TITLE", "title"))


def is_excluded_stage(value: object) -> bool:
    stage = normalized(value)
    return stage in EXCLUDED_STAGES or stage.startswith("новая ")


def mask_email(value: str) -> str:
    local, _, domain = value.partition("@")
    if not domain:
        return ""
    return f"{local[:2]}***@{domain}"


def sender_setting(value: str) -> str:
    """Bitrix expects the display form, while the environment may hold only an address."""
    value = clean(value)
    if not value:
        return ""
    return value if "<" in value and ">" in value else f"MAVIS GROUP <{value}>"


def parse_creator_ids(value: str) -> set[str]:
    return {item.strip() for item in str(value or "").split(",") if item.strip().isdigit()}


def extract_attachment_ids(value: Any) -> list[str]:
    """Return task attached-object ids, preserving source order and uniqueness."""
    raw: list[str] = []

    def walk(item: Any) -> None:
        if isinstance(item, Mapping):
            for child in item.values():
                walk(child)
        elif isinstance(item, (list, tuple, set)):
            for child in item:
                walk(child)
        else:
            text = str(item or "")
            raw.extend(re.findall(r"(?:^|[^A-Za-z0-9])n(\d+)(?:$|[^0-9])", text, flags=re.I))
            if text.strip().isdigit():
                raw.append(text.strip())

    walk(value)
    return list(dict.fromkeys(raw))


def extract_emails(entity: Mapping[str, Any] | None) -> list[str]:
    rows = (entity or {}).get("EMAIL") or []
    if isinstance(rows, Mapping):
        rows = [rows]
    if isinstance(rows, str):
        rows = [{"VALUE": rows}]
    valid: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        value = clean(row.get("VALUE") if isinstance(row, Mapping) else row).lower()
        if re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value) and value not in valid:
            valid.append(value)
    return valid


def select_attachment(files: list[dict[str, str]], task_title: str) -> tuple[dict[str, str] | None, str]:
    """Prefer a clearly named act; accept a sole attachment only when unambiguous."""
    if not files:
        return None, "В задаче нет прикреплённого файла акта."
    acts = [row for row in files if re.search(r"акт|\bact\b", normalized(row.get("name")))]
    if len(acts) == 1:
        return acts[0], ""
    if len(acts) > 1:
        number = re.search(r"\d{3,}", task_title or "")
        if number:
            exact = [row for row in acts if number.group(0) in row.get("name", "")]
            if len(exact) == 1:
                return exact[0], ""
        return None, "В задаче несколько файлов актов: выберите вложение вручную в Bitrix."
    if len(files) == 1:
        return files[0], ""
    return None, "В задаче несколько вложений, но файл акта не распознан."


def payload_result(payload: Any) -> Any:
    return payload.get("result") if isinstance(payload, Mapping) else payload


def task_from_payload(payload: Any) -> dict[str, Any]:
    result = payload_result(payload)
    if isinstance(result, Mapping):
        nested = result.get("task") or result.get("TASK")
        if isinstance(nested, Mapping):
            return dict(nested)
        return dict(result)
    return {}


def comments_from_payload(payload: Any) -> list[str]:
    result = payload_result(payload)
    if isinstance(result, Mapping):
        result = result.get("items") or result.get("comments") or list(result.values())
    out: list[str] = []
    for row in result if isinstance(result, list) else []:
        if isinstance(row, Mapping):
            text = clean(row.get("POST_MESSAGE") or row.get("MESSAGE") or row.get("COMMENT") or row.get("text"))
            if text:
                out.append(text)
    return out


class SendRequest(BaseModel):
    month: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    creator_ids: list[str] = Field(min_length=1, max_length=100)
    task_ids: list[str] = Field(min_length=1, max_length=MAX_SEND)
    body: str = Field(min_length=1, max_length=MAX_BODY_LENGTH)
    confirmed: bool = False


class ScanRequestService:
    def __init__(self, client, storage):
        self.client = client
        self.storage = storage

    async def source(self, month: str, selected_creator_ids: set[str]) -> dict[str, Any]:
        stages_payload, tasks, meta = await asyncio.gather(
            self.client.call("task.stages.get", {"entityId": ACTS_PROJECT_ID}),
            self.client.acts_tasks_for_month(ACTS_PROJECT_ID, month),
            self.client.meta(),
        )
        stages_raw = payload_result(stages_payload) or []
        if isinstance(stages_raw, Mapping):
            stages_raw = list(stages_raw.values())
        stage_names = {
            str(task_value(stage, "ID", "id")): clean(task_value(stage, "TITLE", "title", "NAME", "name"))
            for stage in stages_raw if isinstance(stage, Mapping)
        }
        people = {
            str(row.get("id") or ""): clean(row.get("name"))
            for row in (meta.get("user_options") or [])
            if isinstance(row, Mapping) and row.get("active") and str(row.get("id") or "").strip() and clean(row.get("name"))
        }
        scoped: list[dict[str, Any]] = []
        excluded: list[dict[str, Any]] = []
        for task in tasks or []:
            if not created_date(task).startswith(month):
                continue
            person_id = creator_id(task)
            if not person_id or person_id not in people or person_id not in selected_creator_ids:
                continue
            task_stage = stage_names.get(stage_id(task), "Без стадии")
            row = self.row(task, task_stage, people.get(person_id) or f"ID {person_id}")
            if is_excluded_stage(task_stage):
                excluded.append({**row, "reason": f"Стадия «{task_stage}» исключена"})
            else:
                scoped.append(row)
        creators = [
            {"id": key, "name": name, "selected": key in selected_creator_ids}
            for key, name in sorted(people.items(), key=lambda item: item[1].casefold())
        ]
        return {
            "stage_names": stage_names, "creators": creators,
            "selected": sorted(selected_creator_ids.intersection(people)),
            "scoped": scoped, "excluded": excluded,
        }

    def row(self, task: Mapping[str, Any], task_stage: str, creator_name: str) -> dict[str, Any]:
        ident = task_id(task)
        return {
            "id": ident, "title": title(task), "stage": task_stage,
            "creator_id": creator_id(task), "creator": creator_name,
            "created_at": created_date(task), "deal_id": linked_deal_id(task),
            "chat_id": str(task_value(task, "CHAT_ID", "chatId", "chat_id") or "").strip(),
            "url": f"{self.client.portal}/workgroups/group/{ACTS_PROJECT_ID}/tasks/task/view/{ident}/" if ident else "",
        }

    async def load_fresh_task(self, task_identifier: str) -> dict[str, Any]:
        payload = await self.client.call("tasks.task.get", {
            "taskId": int(task_identifier),
            "select": ["*", "CHAT_ID", "UF_CRM_TASK", "UF_CRM_TASK_DEAL", "UF_TASK_WEBDAV_FILES"],
        })
        task = task_from_payload(payload)
        if not task:
            raise ValueError("Задача не найдена в Bitrix.")
        if str(task_value(task, "GROUP_ID", "groupId", "group_id")) != str(ACTS_PROJECT_ID):
            raise ValueError("Задача не относится к проекту «Акты Счета».")
        return task

    async def task_state(self, task: Mapping[str, Any]) -> str:
        ident = task_id(task)
        try:
            payload = await self.client.call("task.commentitem.getlist", {
                "TASKID": int(ident), "ORDER": {"ID": "DESC"},
            })
        except Exception as exc:
            raise ValueError("Не удалось проверить историю рассылки задачи.") from exc
        joined = "\n".join(comments_from_payload(payload))
        if f"{SENT_MARKER} task={ident}" in joined:
            return "already-sent"
        if f"{PENDING_MARKER} task={ident}" in joined:
            return "already-pending"
        return "ready"

    async def resolve_chat_files(self, task: Mapping[str, Any]) -> tuple[list[dict[str, str]], str]:
        """Get files posted in the new Bitrix task chat through its IM-enabled service.

        The dashboard webhook deliberately has only CRM/task scopes.  New task-card
        files live in the IM chat and are invisible to that webhook, so use the
        narrowly scoped bridge rather than guessing from the task title.
        """
        if not settings.acts_task_files_bridge_url or not settings.acts_task_files_bridge_token:
            return [], ""
        ident = task_id(task)
        if not ident:
            return [], ""
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as session:
                response = await session.post(
                    f"{settings.acts_task_files_bridge_url}/api/internal/acts-task-files",
                    headers={"X-Mavis-Acts-Bridge": settings.acts_task_files_bridge_token},
                    json={"task_id": int(ident)},
                )
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("files") if isinstance(payload, Mapping) else []
            files = [
                {"id": str(row.get("id") or "").strip(), "name": clean(row.get("name"))}
                for row in rows if isinstance(row, Mapping) and str(row.get("id") or "").strip().isdigit()
            ]
            return files, ""
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            return [], f"Не удалось получить файлы из чата задачи: {clean(exc) or 'сервис недоступен'}."

    async def resolve_chat_files_batch(self, rows: list[Mapping[str, Any]]) -> dict[str, list[dict[str, str]]]:
        """Prefetch task-chat files in two Bitrix batch calls through the bridge.

        It is a preview-only optimization.  A failed batch deliberately falls
        back to the single-task verifier, which remains the final authority.
        """
        if not settings.acts_task_files_bridge_url or not settings.acts_task_files_bridge_token:
            return {}
        tasks = [
            {"task_id": int(str(row.get("id") or "")), "chat_id": int(str(row.get("chat_id") or ""))}
            for row in rows
            if str(row.get("id") or "").isdigit() and str(row.get("chat_id") or "").isdigit()
        ][:50]
        if not tasks:
            return {}
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as session:
                response = await session.post(
                    f"{settings.acts_task_files_bridge_url}/api/internal/acts-task-files",
                    headers={"X-Mavis-Acts-Bridge": settings.acts_task_files_bridge_token},
                    json={"tasks": tasks},
                )
            response.raise_for_status()
            payload = response.json()
            raw = payload.get("files_by_task") if isinstance(payload, Mapping) else None
            if not isinstance(raw, Mapping):
                return {}
            return {
                str(task_ident): [
                    {"id": str(file.get("id") or "").strip(), "name": clean(file.get("name"))}
                    for file in files if isinstance(file, Mapping) and str(file.get("id") or "").strip().isdigit()
                ]
                for task_ident, files in raw.items()
                if str(task_ident).isdigit() and isinstance(files, list)
            }
        except (httpx.HTTPError, TypeError, ValueError):
            return {}

    async def resolve_attachment(self, task: Mapping[str, Any], prefetched_chat_files: list[dict[str, str]] | None = None) -> tuple[dict[str, str] | None, str]:
        attached = extract_attachment_ids(task_value(task, "UF_TASK_WEBDAV_FILES", "ufTaskWebdavFiles"))

        async def one(attached_id: str) -> dict[str, str] | None:
            try:
                payload = await self.client.call("disk.attachedObject.get", {"id": int(attached_id)})
                row = payload_result(payload) or {}
                if not isinstance(row, Mapping):
                    return None
                nested = row.get("OBJECT") if isinstance(row.get("OBJECT"), Mapping) else {}
                name = clean(row.get("NAME") or nested.get("NAME") or nested.get("name"))
                return {"id": attached_id, "name": name or f"Файл {attached_id}"}
            except Exception:
                return None

        files = [row for row in await asyncio.gather(*(one(value) for value in attached)) if row]
        if not files:
            if prefetched_chat_files is not None:
                files = prefetched_chat_files
            else:
                chat_files, chat_error = await self.resolve_chat_files(task)
                if chat_error:
                    return None, chat_error
                files = chat_files
        return select_attachment(files, title(task))

    async def resolve_recipient(self, deal_id: str) -> tuple[dict[str, Any] | None, str]:
        if not deal_id:
            return None, "В задаче нет связанной CRM-сделки."
        deal_payload = await self.client.call("crm.deal.get", {"id": int(deal_id)})
        deal = payload_result(deal_payload) or {}
        if not isinstance(deal, Mapping):
            return None, "Связанная CRM-сделка не найдена."
        company_id = str(deal.get("COMPANY_ID") or "").strip()
        contact_id = str(deal.get("CONTACT_ID") or "").strip()
        company_payload, contact_payload = await asyncio.gather(
            self.client.call("crm.company.get", {"id": int(company_id)}) if company_id.isdigit() else _none(),
            self.client.call("crm.contact.get", {"id": int(contact_id)}) if contact_id.isdigit() else _none(),
        )
        company = payload_result(company_payload) or {}
        contact = payload_result(contact_payload) or {}
        company_emails = extract_emails(company if isinstance(company, Mapping) else {})
        if len(company_emails) == 1:
            return {"email": company_emails[0], "entity_id": company_id, "entity_type_id": 4, "source": "компания", "deal": deal}, ""
        if len(company_emails) > 1:
            return None, "У компании несколько e-mail: выберите основной адрес в CRM."
        contact_emails = extract_emails(contact if isinstance(contact, Mapping) else {})
        if len(contact_emails) == 1:
            return {"email": contact_emails[0], "entity_id": contact_id, "entity_type_id": 3, "source": "контакт", "deal": deal}, ""
        if len(contact_emails) > 1:
            return None, "У контакта несколько e-mail: выберите основной адрес в CRM."
        return None, "В связанной сделке нет единственного e-mail компании или контакта."

    async def prepare(self, task_identifier: str, month: str, creator_ids: set[str], stage_names: Mapping[str, str], prefetched_chat_files: list[dict[str, str]] | None = None) -> dict[str, Any]:
        try:
            task = await self.load_fresh_task(task_identifier)
            if not created_date(task).startswith(month):
                return {"ok": False, "reason": "Задача создана вне выбранного месяца."}
            if creator_id(task) not in creator_ids:
                return {"ok": False, "reason": "У задачи изменился постановщик."}
            stage = stage_names.get(stage_id(task), "Без стадии")
            if is_excluded_stage(stage):
                return {"ok": False, "reason": f"Задача перешла в исключённую стадию «{stage}»."}
            state = await self.task_state(task)
            if state != "ready":
                return {"ok": False, "reason": "Письмо уже отправлено." if state == "already-sent" else "Отправка уже начата и ждёт ручной сверки."}
            attachment, attachment_error = await self.resolve_attachment(task, prefetched_chat_files)
            if not attachment:
                return {"ok": False, "reason": attachment_error}
            deal_id = linked_deal_id(task)
            recipient, recipient_error = await self.resolve_recipient(deal_id)
            if not recipient:
                return {"ok": False, "reason": recipient_error}
            return {"ok": True, "task": task, "stage": stage, "attachment": attachment, "recipient": recipient, "deal_id": deal_id}
        except Exception as exc:
            return {"ok": False, "reason": clean(exc) or "Не удалось проверить задачу."}

    async def preview(self, month: str, creator_ids: set[str]) -> dict[str, Any]:
        scope = await self.source(month, creator_ids)
        creator_ids = set(scope["selected"])
        if not creator_ids:
            return {"ok": True, "month": month, "creators": scope["creators"], "selected": [], "ready": [], "blocked": [], "excluded": [], "subject": SUBJECT, "body": BODY, "sending_available": bool(settings.acts_scan_email_from)}
        # The chat bridge batches these reads into two Bitrix REST requests.
        # We still verify every task fresh below before presenting it.
        prefetched_chat_files = await self.resolve_chat_files_batch(scope["scoped"])
        semaphore = asyncio.Semaphore(6)

        async def check(row: dict[str, Any]) -> dict[str, Any]:
            async with semaphore:
                prepared = await self.prepare(
                    row["id"], month, creator_ids, scope["stage_names"],
                    prefetched_chat_files=prefetched_chat_files.get(row["id"]),
                )
            if prepared.get("ok"):
                return {**row, "email": mask_email(prepared["recipient"]["email"]), "recipient_source": prepared["recipient"]["source"], "file": prepared["attachment"]["name"]}
            return {**row, "reason": prepared.get("reason") or "Не удалось проверить задачу."}

        results = await asyncio.gather(*(check(row) for row in scope["scoped"]))
        ready = [row for row in results if "reason" not in row]
        blocked = [row for row in results if "reason" in row]
        return {
            "ok": True, "month": month, "creators": scope["creators"],
            "selected": sorted(creator_ids), "ready": ready, "blocked": blocked, "excluded": scope["excluded"],
            "subject": SUBJECT, "body": BODY, "sending_available": bool(settings.acts_scan_email_from),
            "sending_reason": "На сервере не настроен ACTS_SCAN_EMAIL_FROM." if not settings.acts_scan_email_from else "",
        }

    async def add_comment(self, task: Mapping[str, Any], text: str) -> None:
        await self.client.call("task.commentitem.add", {"TASKID": int(task_id(task)), "FIELDS": {"POST_MESSAGE": text}})

    async def add_audit(self, entry: dict[str, Any]) -> None:
        rows = self.storage.get_setting(AUDIT_KEY, [])
        rows = rows if isinstance(rows, list) else []
        self.storage.set_setting(AUDIT_KEY, [entry, *rows][:1000])

    async def send_one(self, task_identifier: str, month: str, creator_ids: set[str], stage_names: Mapping[str, str], actor: str, body: str = BODY) -> dict[str, Any]:
        prepared = await self.prepare(task_identifier, month, creator_ids, stage_names)
        if not prepared.get("ok"):
            return {"task_id": task_identifier, "status": "blocked", "reason": prepared.get("reason")}
        task = prepared["task"]
        entry = {
            "task_id": task_id(task), "deal_id": prepared["deal_id"], "actor": actor,
            "attempted_at": datetime.now(timezone.utc).isoformat(), "status": "pending",
            "email": mask_email(prepared["recipient"]["email"]), "file": prepared["attachment"]["name"],
        }
        try:
            await self.add_audit(entry)
            await self.add_comment(task, "\n".join([
                "Запрос на скан подписанного акта принят в обработку. Повторно автоматически не отправлять до фиксации результата.",
                f"{PENDING_MARKER} task={task_id(task)}",
            ]))
            deal = prepared["recipient"]["deal"]
            await self.client.call("crm.activity.add", {"fields": {
                "TYPE_ID": 4, "SUBJECT": SUBJECT, "DESCRIPTION": body, "DESCRIPTION_TYPE": 1,
                "DIRECTION": 2, "OWNER_TYPE_ID": 2, "OWNER_ID": int(prepared["deal_id"]),
                "RESPONSIBLE_ID": int(deal.get("ASSIGNED_BY_ID") or 0), "COMPLETED": "Y",
                "SETTINGS": {"MESSAGE_FROM": sender_setting(settings.acts_scan_email_from)},
                "COMMUNICATIONS": [{"VALUE": prepared["recipient"]["email"], "ENTITY_ID": int(prepared["recipient"]["entity_id"]), "ENTITY_TYPE_ID": prepared["recipient"]["entity_type_id"], "TYPE": "EMAIL"}],
                "STORAGE_TYPE_ID": 3, "STORAGE_ELEMENT_IDS": [f"n{prepared['attachment']['id']}"],
            }})
            await self.add_comment(task, "\n".join([
                "Запрос на скан подписанного акта отправлен клиенту по e-mail.",
                f"Файл: {prepared['attachment']['name']}.", f"Получатель: {mask_email(prepared['recipient']['email'])}.",
                f"{SENT_MARKER} task={task_id(task)}",
            ]))
            entry["status"] = "sent"
            entry["sent_at"] = datetime.now(timezone.utc).isoformat()
            await self.add_audit(entry)
            return {"task_id": task_id(task), "title": title(task), "status": "sent", "email": entry["email"], "file": entry["file"]}
        except Exception as exc:
            entry["status"] = "blocked"
            entry["reason"] = clean(exc) or "Не удалось подтвердить отправку."
            entry["finished_at"] = datetime.now(timezone.utc).isoformat()
            try:
                await self.add_audit(entry)
            except Exception:
                pass
            return {"task_id": task_id(task), "title": title(task), "status": "blocked", "reason": entry["reason"]}


async def _none() -> dict[str, Any]:
    return {}


def register(app, client, storage, require_full, request_identity):
    service = ScanRequestService(client, storage)

    @app.get("/api/acts-scan-request/preview")
    async def acts_scan_request_preview(request: Request, month: str = "", creator_ids: str = ""):
        require_full(request)
        selected_month = valid_month(month, datetime.now().strftime("%Y-%m"))
        try:
            return await service.preview(selected_month, parse_creator_ids(creator_ids))
        except Exception as exc:
            raise HTTPException(503, "Не удалось подготовить рассылку актов.") from exc

    @app.post("/api/acts-scan-request/send")
    async def acts_scan_request_send(request: Request, body: SendRequest):
        require_full(request)
        if request.headers.get("x-mavis-action") != "send-acts-scan-request":
            raise HTTPException(403, "Подтвердите запуск из дашборда.")
        if not body.confirmed:
            raise HTTPException(400, "Перед запуском подтвердите отправку.")
        if not settings.acts_scan_email_from:
            raise HTTPException(503, "На сервере не настроен ACTS_SCAN_EMAIL_FROM.")
        creator_ids = {str(value).strip() for value in body.creator_ids if str(value).strip().isdigit()}
        task_ids = list(dict.fromkeys(str(value).strip() for value in body.task_ids if str(value).strip().isdigit()))
        if not creator_ids or not task_ids:
            raise HTTPException(400, "Выберите постановщиков и хотя бы одну проверенную задачу.")
        identity = request_identity(request)
        actor = f"Bitrix user {identity.user_id}" if identity else "dashboard full access"
        async with _send_lock:
            scope = await service.source(body.month, creator_ids)
            creator_ids = set(scope["selected"])
            permitted = {row["id"] for row in scope["scoped"]}
            requested = [ident for ident in task_ids if ident in permitted]
            if not requested:
                raise HTTPException(409, "Выбранные задачи уже не подходят под условия рассылки. Обновите предпросмотр.")
            results: list[dict[str, Any]] = []
            consecutive_errors = 0
            for ident in requested:
                result = await service.send_one(ident, body.month, creator_ids, scope["stage_names"], actor, body.body.strip())
                results.append(result)
                if result.get("status") == "sent":
                    consecutive_errors = 0
                else:
                    consecutive_errors += 1
                    if consecutive_errors >= 3:
                        results.append({"status": "stopped", "reason": "Остановлено после трёх подряд блокировок; проверьте предпросмотр."})
                        break
            return {"ok": True, "results": results, "sent": sum(row.get("status") == "sent" for row in results)}

    @app.get("/api/acts-scan-request/journal")
    async def acts_scan_request_journal(request: Request, limit: int = 50):
        require_full(request)
        rows = storage.get_setting(AUDIT_KEY, [])
        return {"rows": (rows if isinstance(rows, list) else [])[:max(1, min(500, limit))]}
