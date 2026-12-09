import asyncio
import unittest
from datetime import datetime
from unittest.mock import AsyncMock

from app.bitrix import BitrixClient


class BitrixNpsTaskFetchTests(unittest.TestCase):
    def test_meta_keeps_inactive_users_for_historical_reporting(self):
        async def check():
            client = BitrixClient("https://example.bitrix24.by/rest/1/token")
            client.list_all = AsyncMock(side_effect=[
                [{"ID": "1", "NAME": "Активный", "LAST_NAME": "Эксперт"}],
                [{"ID": "2", "NAME": "Иоланта", "LAST_NAME": "Кананович"}],
                [],
            ])
            client.call = AsyncMock(side_effect=[{"result": {}}, {"result": {}}])
            try:
                meta = await client.meta()
            finally:
                await client.close()

            self.assertEqual(meta["users"]["1"], "Активный Эксперт")
            self.assertEqual(meta["users"]["2"], "Иоланта Кананович")
            self.assertEqual(meta["user_options"], [
                {"id": "1", "name": "Активный Эксперт", "active": True},
                {"id": "2", "name": "Иоланта Кананович", "active": False},
            ])
            self.assertEqual(client.list_all.await_args_list[0].args[1]["FILTER"], {"ACTIVE": "Y"})
            self.assertEqual(client.list_all.await_args_list[1].args[1]["FILTER"], {"ACTIVE": "N"})

        asyncio.run(check())

    def test_fetches_project_tasks_without_server_side_status_or_date_filters(self):
        async def check():
            client = BitrixClient("https://example.bitrix24.by/rest/1/token")
            client.list_all = AsyncMock(side_effect=[[], [
                {"ID": "1", "GROUP_ID": "114"},
                {"ID": "2", "GROUP_ID": "113"},
            ]])
            try:
                rows = await client.tasks_for_group(
                    114,
                    datetime.fromisoformat("2026-09-14T00:00:00+03:00"),
                    datetime.fromisoformat("2026-09-21T00:00:00+03:00"),
                )
            finally:
                await client.close()

            params = client.list_all.await_args.args[1]
            self.assertEqual(client.list_all.await_count, 2)
            self.assertEqual(params["filter"], {})
            self.assertIn("GROUP_ID", params["select"])
            self.assertIn("DESCRIPTION", params["select"])
            self.assertEqual(rows, [{"ID": "1", "GROUP_ID": "114"}])

        asyncio.run(check())

    def test_acts_task_fetch_includes_the_linked_crm_deal(self):
        async def check():
            client = BitrixClient("https://example.bitrix24.by/rest/1/token")
            client.list_all = AsyncMock(return_value=[{"ID": "1", "GROUP_ID": "36", "UF_CRM_TASK": "D_900"}])
            try:
                rows = await client.acts_tasks_for_month(36, "2026-09")
            finally:
                await client.close()

            params = client.list_all.await_args.args[1]
            self.assertEqual(rows, [{"ID": "1", "GROUP_ID": "36", "UF_CRM_TASK": "D_900"}])
            self.assertIn("UF_CRM_TASK_DEAL", params["select"])
            self.assertIn("UF_CRM_TASK", params["select"])
            self.assertIn("RESPONSIBLE_ID", params["select"])
            self.assertIn("UF_TASK_WEBDAV_FILES", params["select"])

        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
