import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from bot.database import Database
from bot.group_directory import GroupIndex
from bot.handlers import GroupSearch, build_router
from bot.models import DaySchedule, Lesson
from bot.service import ScheduleService


class GroupSearchTest(unittest.IsolatedAsyncioTestCase):
    async def test_group_catalog_refreshes_and_ranks_clicks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "bot.sqlite3")
            await db.initialize()
            try:
                await db.upsert_user(42, "ИС2-261-ОБ", 1, None, None)
                await db.upsert_user(43, "ИС2-261-ОБ", 2, None, None)
                await db.upsert_user(44, "ИМ2-261-ОБ", 2, None, None)
                service = ScheduleService(None, db, None, ZoneInfo("Europe/Moscow"), None)
                await service.refresh_search_catalogs()
                self.assertEqual(service.group_directory()[0].name, "ИС2-261-ОБ")
                self.assertEqual([group.name for group in service.find_groups("261")],
                                 ["ИС2-261-ОБ", "ИМ2-261-ОБ"])

                service.record_group_click("ИМ2-261-ОБ")
                await db.remember_group("ИС2-262-ОБ")
                await service.refresh_search_catalogs()
                self.assertEqual(service.group_directory()[0].name, "ИМ2-261-ОБ")
                indexed = service.find_groups("ис2 – 262")[0]
                self.assertEqual(indexed.name, "ИС2-262-ОБ")
                self.assertIs(service.group_by_id(indexed.id), indexed)
            finally:
                await db.close()

    async def test_catalog_search_paginates_and_opens_group_schedule_card(self) -> None:
        index = GroupIndex.build(f"ИС2-{261 + i}-ОБ" for i in range(8))
        tz = ZoneInfo("Europe/Moscow")
        today = date(2026, 12, 8)
        name = "ИС2-267-ОБ"
        own = Lesson(time(8), time(9, 30), "Первая подгруппа", 1, groups=(name,))
        other = Lesson(time(8), time(9, 30), "Вторая подгруппа", 2, groups=(name,))
        schedules = {
            today: DaySchedule(today, (own, other)),
            date(2026, 12, 14): DaySchedule(date(2026, 12, 14), (own,)),
        }
        db = SimpleNamespace(get_user=AsyncMock(return_value={
            "group_name": name, "subgroup": 1, "highlight_current": 0,
        }))
        service = SimpleNamespace(
            group_directory=lambda: index.entries, find_groups=index.find, group_by_id=index.by_id.get,
            record_group_click=Mock(), group_search_schedules=AsyncMock(return_value=schedules),
            timezone=tz,
        )
        router = build_router(db, service, SimpleNamespace(), "")
        handlers = {item.callback.__name__: item.callback
                    for item in router.callback_query.handlers + router.message.handlers}
        state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=42, user_id=42))
        message = SimpleNamespace(
            text="ис2", answer=AsyncMock(), edit_text=AsyncMock(), delete=AsyncMock(),
            chat=SimpleNamespace(id=42),
        )
        callback = SimpleNamespace(data="search:group", message=message, answer=AsyncMock())
        await handlers["browse_search_groups"](callback, state)
        self.assertEqual(await state.get_state(), GroupSearch.waiting_for_name.state)
        self.assertIn("Напиши название группы", message.edit_text.await_args.args[0])

        await handlers["search_group_by_name"](message, state)
        rows = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn("Страница 1 из 2", message.answer.await_args.args[0])
        callback.data = rows[-2][0].callback_data
        await handlers["browse_search_groups"](callback, state)
        self.assertIn("Страница 2 из 2", message.edit_text.await_args.args[0])
        rows = message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        callback.data = rows[0][0].callback_data
        self.assertLessEqual(len(callback.data.encode()), 64)
        await handlers["open_search_group"](callback, state)
        self.assertIn(name, message.edit_text.await_args.args[0])
        service.record_group_click.assert_called_once_with(name)
        service.group_search_schedules.assert_not_awaited()

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.combine(today, time(8), tzinfo=tz)
            card = message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
            callback.data = card[0][0].callback_data
            message.answer.reset_mock()
            await handlers["show_search_schedule"](callback, state)
            day_text = message.answer.await_args_list[0].args[0]
            self.assertIn("Первая подгруппа", day_text)
            self.assertNotIn("Вторая подгруппа", day_text)
            card = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([button.text for button in card[0]], ["🌙 Завтра", "🗓 Неделя"])
            callback.data = card[0][1].callback_data
            await handlers["show_search_schedule"](callback, state)
            weeks = message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([row[0].text for row in weeks], ["07–13 декабря", "14–20 декабря"])
            callback.data = weeks[1][0].callback_data
            message.answer.reset_mock()
            await handlers["show_search_schedule"](callback, state)
            self.assertEqual(message.answer.await_count, 9)
            self.assertIn("14–20 декабря", message.answer.await_args_list[0].args[0])
            self.assertIn(name, message.answer.await_args_list[-1].args[0])

        message.text = " ис2 – 267 – об "
        await handlers["search_group_by_name"](message, state)
        self.assertIn(name, message.answer.await_args.args[0])

    async def test_exact_unknown_group_uses_site_and_records_valid_group(self) -> None:
        name = "ПИ2-267-ОБ"
        day = date(2026, 12, 8)
        lesson = Lesson(time(8), time(9, 30), "Математика", None)
        service = SimpleNamespace(
            find_groups=lambda query: (), timezone=ZoneInfo("Europe/Moscow"),
            group_search_schedules=AsyncMock(return_value={day: DaySchedule(day, (lesson,))}),
        )
        db = SimpleNamespace(remember_group=AsyncMock())
        router = build_router(db, service, SimpleNamespace(), "")
        handler = next(item.callback for item in router.message.handlers
                       if item.callback.__name__ == "search_group_by_name")
        state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=42, user_id=42))
        response = SimpleNamespace(edit_text=AsyncMock())
        message = SimpleNamespace(text="267", answer=AsyncMock(return_value=response))
        await handler(message, state)
        service.group_search_schedules.assert_not_awaited()
        message.text = name.lower()
        await handler(message, state)
        db.remember_group.assert_awaited_once_with(name)
        self.assertIn(name, response.edit_text.await_args.args[0])
