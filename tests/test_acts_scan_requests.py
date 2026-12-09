import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.acts_scan_requests import (
    BODY,
    EXCLUDED_STAGES,
    extract_attachment_ids,
    extract_emails,
    is_excluded_stage,
    sender_setting,
    select_attachment,
)
from app.acts_scan_requests import ScanRequestService


class ActsScanRequestRulesTests(unittest.TestCase):
    def test_all_agreed_stages_are_excluded_and_an_active_stage_is_not(self):
        for stage in EXCLUDED_STAGES:
            self.assertTrue(is_excluded_stage(stage))
        self.assertTrue(is_excluded_stage("Новая задача"))
        self.assertFalse(is_excluded_stage("На подписи"))

    def test_extracts_unique_attached_object_ids_without_ordinary_numbers(self):
        self.assertEqual(
            extract_attachment_ids(["n12", {"first": "n13", "second": "n12"}, "Документ 2026"]),
            ["12", "13"],
        )

    def test_attachment_selection_never_chooses_arbitrarily_among_multiple_files(self):
        chosen, reason = select_attachment(
            [{"id": "10", "name": "акт 103.pdf"}, {"id": "11", "name": "счет.pdf"}],
            "Клиент 103",
        )
        self.assertEqual(chosen["id"], "10")
        self.assertEqual(reason, "")

        chosen, reason = select_attachment(
            [{"id": "10", "name": "акт.pdf"}, {"id": "11", "name": "счет.pdf"}],
            "Клиент",
        )
        self.assertEqual(chosen["id"], "10")
        self.assertEqual(reason, "")

        chosen, reason = select_attachment(
            [{"id": "10", "name": "файл.pdf"}, {"id": "11", "name": "счет.pdf"}],
            "Клиент",
        )
        self.assertIsNone(chosen)
        self.assertIn("несколько вложений", reason)

    def test_email_requires_a_valid_unique_crm_value(self):
        self.assertEqual(extract_emails({"EMAIL": [{"VALUE": " Client@Example.by "}, {"VALUE": "client@example.by"}]}), ["client@example.by"])
        self.assertEqual(extract_emails({"EMAIL": [{"VALUE": "не адрес"}]}), [])
        self.assertIn("Бухгалтерия закрывает месяц", BODY)
        self.assertEqual(sender_setting("mavis@example.by"), "MAVIS GROUP <mavis@example.by>")

    def test_source_filters_by_task_creator_and_lists_active_bitrix_users_only(self):
        class Client:
            portal = "https://example.bitrix24.by"

            async def call(self, method, params=None):
                if method != "task.stages.get":
                    raise AssertionError(method)
                return {"result": [{"ID": "5", "TITLE": "На подписи"}]}

            async def acts_tasks_for_month(self, project_id, month):
                return [{
                    "ID": "77", "TITLE": "Акт 200", "CREATED_DATE": "2026-12-02T10:00:00+03:00",
                    "CREATED_BY": "10", "RESPONSIBLE_ID": "20", "STAGE_ID": "5",
                }]

            async def meta(self):
                return {
                    "users": {"10": "Постановщик", "20": "Исполнитель", "30": "Без задач"},
                    "user_options": [
                        {"id": "10", "name": "Постановщик", "active": True},
                        {"id": "20", "name": "Исполнитель", "active": True},
                        {"id": "30", "name": "Без задач", "active": False},
                    ],
                }

        async def check():
            scope = await ScanRequestService(Client(), object()).source("2026-12", {"10"})
            self.assertEqual([row["id"] for row in scope["scoped"]], ["77"])
            self.assertEqual(scope["scoped"][0]["creator"], "Постановщик")
            self.assertEqual([row["name"] for row in scope["creators"]], ["Исполнитель", "Постановщик"])

        asyncio.run(check())

    def test_history_check_does_not_use_unsupported_comment_text_filter(self):
        class Client:
            async def call(self, method, params=None):
                self.method = method
                self.params = params or {}
                return {"result": []}

        async def check():
            client = Client()
            state = await ScanRequestService(client, object()).task_state({"ID": "77"})
            self.assertEqual(state, "ready")
            self.assertEqual(client.method, "task.commentitem.getlist")
            self.assertNotIn("FILTER", client.params)

        asyncio.run(check())

    def test_send_uses_crm_email_activity_with_the_task_attachment(self):
        class Client:
            portal = "https://example.bitrix24.by"

            def __init__(self):
                self.calls = []

            async def call(self, method, params=None):
                self.calls.append((method, params or {}))
                if method == "tasks.task.get":
                    return {"result": {"task": {
                        "ID": "77", "TITLE": "Акт 200", "GROUP_ID": "36", "CREATED_DATE": "2026-12-02T10:00:00+03:00",
                        "CREATED_BY": "15", "RESPONSIBLE_ID": "27", "STAGE_ID": "5", "UF_CRM_TASK": ["D_500"], "UF_TASK_WEBDAV_FILES": ["n901"],
                    }}}
                if method == "task.commentitem.getlist":
                    return {"result": []}
                if method == "disk.attachedObject.get":
                    return {"result": {"NAME": "Акт 200.pdf"}}
                if method == "crm.deal.get":
                    return {"result": {"ID": "500", "COMPANY_ID": "20", "ASSIGNED_BY_ID": "15"}}
                if method == "crm.company.get":
                    return {"result": {"EMAIL": [{"VALUE": "client@example.by"}]}}
                if method == "task.commentitem.add":
                    return {"result": 1}
                if method == "crm.activity.add":
                    return {"result": 1}
                return {"result": {}}

        class Storage:
            def __init__(self):
                self.rows = []

            def get_setting(self, key, default):
                return self.rows or default

            def set_setting(self, key, value):
                self.rows = value

        async def check():
            client, storage = Client(), Storage()
            service = ScanRequestService(client, storage)
            with patch("app.acts_scan_requests.settings", SimpleNamespace(acts_scan_email_from="mavis@example.by")):
                result = await service.send_one("77", "2026-12", {"15"}, {"5": "На подписи"}, "director", "Изменённый текст письма")
            self.assertEqual(result["status"], "sent")
            activity = next(params for method, params in client.calls if method == "crm.activity.add")
            fields = activity["fields"]
            self.assertEqual(fields["SUBJECT"], "Акт выполненных работ")
            self.assertEqual(fields["COMMUNICATIONS"][0]["VALUE"], "client@example.by")
            self.assertEqual(fields["STORAGE_ELEMENT_IDS"], ["n901"])
            self.assertEqual(fields["SETTINGS"]["MESSAGE_FROM"], "MAVIS GROUP <mavis@example.by>")
            self.assertEqual(fields["DESCRIPTION"], "Изменённый текст письма")

        asyncio.run(check())

    def test_uses_chat_bridge_when_task_has_no_classic_attachment(self):
        class Client:
            portal = "https://example.bitrix24.by"

        async def check():
            service = ScanRequestService(Client(), object())
            with patch("app.acts_scan_requests.settings", SimpleNamespace(
                acts_task_files_bridge_url="https://bridge.example",
                acts_task_files_bridge_token="secret",
            )), patch.object(service, "resolve_chat_files", return_value=([{"id": "901", "name": "Акт 200.pdf"}], "")):
                file, reason = await service.resolve_attachment({"ID": "77", "TITLE": "Акт 200"})
            self.assertEqual(file, {"id": "901", "name": "Акт 200.pdf"})
            self.assertEqual(reason, "")

        asyncio.run(check())

    def test_preview_attachment_uses_batch_prefetched_chat_file(self):
        class Client:
            portal = "https://example.bitrix24.by"

        async def check():
            service = ScanRequestService(Client(), object())
            with patch.object(service, "resolve_chat_files", side_effect=AssertionError("single-task bridge must not run")):
                file, reason = await service.resolve_attachment(
                    {"ID": "77", "TITLE": "Акт 200"},
                    prefetched_chat_files=[{"id": "901", "name": "Акт 200.pdf"}],
                )
            self.assertEqual(file, {"id": "901", "name": "Акт 200.pdf"})
            self.assertEqual(reason, "")

        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
