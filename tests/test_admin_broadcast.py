import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import CopyMessage

from bot.admin import build_admin_router
from bot.database import Database
from bot.keyboards import MAIN_KEYBOARD_VERSION, main_keyboard


class BroadcastMenuRefreshTest(unittest.IsolatedAsyncioTestCase):
    async def test_updates_stale_keyboards_and_retries_failed_refreshes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "bot.sqlite3")
            self.addAsyncCleanup(db.close)
            await db.initialize()
            for chat_id in range(1, 7):
                group = "OTHER" if chat_id == 6 else "TEST"
                await db.upsert_user(chat_id, group, 1, None, None)
            await db.set_menu_version(2, MAIN_KEYBOARD_VERSION)

            method = CopyMessage(chat_id=3, from_chat_id=99, message_id=42)
            failure = RuntimeError("copy failed")
            bot = SimpleNamespace(copy_message=AsyncMock(side_effect=[
                None, None, TelegramRetryAfter(method, "wait", retry_after=1),
                None, failure, TelegramForbiddenError(method, "blocked"),
            ]))
            reporter = SimpleNamespace(report=AsyncMock())
            router = build_admin_router(bot, db, {99}, reporter)
            confirm = next(
                item.callback for item in router.callback_query.handlers
                if item.callback.__name__ == "confirm_broadcast"
            )
            state = SimpleNamespace(clear=AsyncMock(), get_data=AsyncMock(return_value={
                "source_chat_id": 99, "source_message_id": 42, "target_group": "TEST",
            }))
            callback = SimpleNamespace(
                from_user=SimpleNamespace(id=99), answer=AsyncMock(),
                message=SimpleNamespace(edit_text=AsyncMock()),
            )

            with patch("bot.admin.asyncio.sleep", new_callable=AsyncMock) as sleep:
                await confirm(callback, state)

            menu = main_keyboard()
            self.assertEqual(bot.copy_message.await_args_list, [
                call(1, 99, 42, reply_markup=menu), call(2, 99, 42),
                call(3, 99, 42, reply_markup=menu), call(3, 99, 42, reply_markup=menu),
                call(4, 99, 42, reply_markup=menu), call(5, 99, 42, reply_markup=menu),
            ])
            sleep.assert_awaited_once_with(1)
            for chat_id in (1, 2, 3):
                self.assertEqual((await db.get_user(chat_id))["menu_version"], MAIN_KEYBOARD_VERSION)
            for chat_id in (4, 5, 6):
                self.assertLess((await db.get_user(chat_id))["menu_version"], MAIN_KEYBOARD_VERSION)
            self.assertFalse((await db.get_user(5))["active"])
            report = callback.message.edit_text.await_args.args[0]
            self.assertIn("Доставлено: <b>3</b>", report)
            self.assertIn("Не доставлено: <b>2</b>", report)
            reporter.report.assert_awaited_once_with("Ошибки массовой рассылки", failure)
