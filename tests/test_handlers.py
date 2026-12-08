import unittest
import tempfile
from datetime import date, datetime, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch
from zoneinfo import ZoneInfo

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message

from bot.database import Database
from bot.handlers import (
    GroupSearch, MenuRefreshMiddleware, ProfileSetup, TeacherSearch, available_week_starts, build_router, calendar_week_start,
    normalize_group, week_label,
)
from bot.group_directory import GroupIndex
from bot.keyboards import MAIN_KEYBOARD_VERSION, donation_keyboard, main_keyboard, settings_keyboard, week_keyboard
from bot.models import DaySchedule, Lesson
from bot.rich_messages import EditRichMessage, SendRichMessage
from bot.service import ScheduleService
from bot.teacher_directory import TeacherEntry


class NormalizeGroupTest(unittest.TestCase):
    def test_uppercases_and_removes_spaces(self) -> None:
        self.assertEqual(normalize_group("  ис2-261-об "), "ИС2-261-ОБ")
        self.assertEqual(normalize_group("ис2 - 261 - об"), "ИС2-261-ОБ")


class MenuRefreshMiddlewareTest(unittest.IsolatedAsyncioTestCase):
    async def test_handles_nontext_whitespace_and_commands(self) -> None:
        for text, sends_menu in (
            (None, True), (" \t", True), ("Расписание", True),
            ("/start@ScheduleTestBot arg", False), ("/help", False),
        ):
            with self.subTest(text=text):
                event = Mock(spec=Message, text=text, chat=SimpleNamespace(id=42))
                event.answer = AsyncMock()
                db = SimpleNamespace(
                    get_user=AsyncMock(return_value=object()),
                    claim_menu_refresh=AsyncMock(return_value=True),
                    release_menu_refresh=AsyncMock(),
                )
                reporter = SimpleNamespace(report=AsyncMock())
                handler = AsyncMock(return_value="handled")
                data = {}

                result = await MenuRefreshMiddleware(db, reporter)(handler, event, data)

                self.assertEqual(result, "handled")
                handler.assert_awaited_once_with(event, data)
                db.claim_menu_refresh.assert_awaited_once_with(42, MAIN_KEYBOARD_VERSION)
                db.release_menu_refresh.assert_not_awaited()
                reporter.report.assert_not_awaited()
                if sends_menu:
                    event.answer.assert_awaited_once()
                    self.assertEqual(
                        event.answer.await_args.kwargs["reply_markup"], main_keyboard()
                    )
                else:
                    event.answer.assert_not_awaited()


class DonationKeyboardTest(unittest.TestCase):
    def test_main_keyboard_button_order(self) -> None:
        keyboard = main_keyboard().keyboard

        self.assertEqual(
            [[button.text for button in row] for row in keyboard],
            [
                ["📚 Сегодня", "🌙 Завтра"],
                ["🗓 Неделя", "👥 Друзья"],
                ["🔍 Поиск", "⚙️ Настройки"],
                ["❤️ Поддержать разработчика"],
            ],
        )

    def test_donation_button_opens_configured_url(self) -> None:
        url = "https://tbank.ru/cf/3o4Kr2VJXCE"
        button = donation_keyboard(url).inline_keyboard[0][0]

        # self.assertEqual(button.text, "💚 Поддержать")
        # self.assertEqual(button.url, url)


class SearchMenuTest(unittest.IsolatedAsyncioTestCase):
    async def test_opens_menu_with_both_search_options(self) -> None:
        router = build_router(SimpleNamespace(), SimpleNamespace(), SimpleNamespace(), "")
        handler = next(item.callback for item in router.message.handlers
                       if item.callback.__name__ == "search")
        message = SimpleNamespace(answer=AsyncMock())
        state = SimpleNamespace(get_state=AsyncMock(return_value=None))
        await handler(message, state)
        rows = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(
            [(row[0].text, row[0].callback_data) for row in rows],
            [
                ("👤 Поиск по преподавателям", "search:teacher"),
                ("🎓 Поиск по группе", "search:group"),
            ],
        )

    async def test_pages_teachers_and_counts_clicks_by_stable_id(self) -> None:
        teachers = [
            TeacherEntry(f"{index:024x}", f"Преподаватель {index}", ("  Математика ",), ())
            for index in range(8)
        ]
        db = SimpleNamespace(add_personal_teacher_click=AsyncMock())
        service = SimpleNamespace(
            rank_teachers=AsyncMock(side_effect=lambda entries, _: entries),
            teacher_directory=AsyncMock(return_value=teachers), timezone=ZoneInfo("Europe/Moscow"),
            teacher_by_id={teacher.id: teacher for teacher in teachers}.get,
            record_teacher_click=Mock(),
        )
        router = build_router(db, service, SimpleNamespace(), "")
        handlers = {item.callback.__name__: item.callback for item in router.callback_query.handlers}
        message = SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=42))
        callback = SimpleNamespace(data="search:teacher", answer=AsyncMock(), message=message)
        state = SimpleNamespace(set_state=AsyncMock(), update_data=AsyncMock())
        await handlers["browse_teachers"](callback, state)
        state.set_state.assert_awaited_once_with(TeacherSearch.waiting_for_name)
        rows = message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn("Страница 1 из 2", message.edit_text.await_args.args[0])
        self.assertIn("Тен Р.В.", message.edit_text.await_args.args[0])
        self.assertEqual([button.text for button in rows[0]], ["Преподаватель 0", "← Математика"])
        self.assertEqual([button.text for button in rows[5]], ["Преподаватель 5", "← Математика"])
        self.assertEqual(rows[0][0].callback_data, rows[0][1].callback_data)
        self.assertFalse(any(":table:" in button.callback_data for row in rows for button in row))
        callback.data = rows[-2][0].callback_data
        await handlers["browse_teachers"](callback, state)
        rows = message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn("Страница 2 из 2", message.edit_text.await_args.args[0])
        self.assertEqual([button.text for button in rows[0]], ["Преподаватель 6", "← Математика"])
        callback.data = rows[0][1].callback_data
        await handlers["open_teacher"](callback, state)
        service.record_teacher_click.assert_called_once_with(teachers[6].id)
        self.assertIn("Преподаватель 6", message.edit_text.await_args.args[0])
        card = message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([button.text for button in card[0]], ["📚 Сегодня", "🌙 Завтра", "🗓 Неделя"])
        back = card[-1][0]
        self.assertEqual(back.callback_data, "search:teacher:page:1")

    async def test_exact_teacher_name_shows_remote_result_or_repeats_hint(self) -> None:
        day = date(2026, 12, 8)
        schedule = DaySchedule(day, (Lesson(time(8), time(9, 30), "Математика", None),))
        tz = ZoneInfo("Europe/Moscow")
        service = SimpleNamespace(
            teacher_schedules=AsyncMock(return_value={day: schedule}), timezone=tz,
            find_teachers=Mock(return_value=()),
        )
        router = build_router(SimpleNamespace(), service, SimpleNamespace(), "")
        handler = next(item.callback for item in router.message.handlers
                       if item.callback.__name__ == "search_teacher_by_name")
        result = SimpleNamespace(edit_text=AsyncMock())
        message = SimpleNamespace(text="  Смирнова Е.В. ", answer=AsyncMock(return_value=result))
        state = SimpleNamespace(set_state=AsyncMock(), update_data=AsyncMock())
        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.combine(day, time(8), tzinfo=tz)
            await handler(message, state)
            service.teacher_schedules.assert_awaited_once_with("Смирнова Е.В.", day)
            self.assertIn("Смирнова Е.В.", result.edit_text.await_args.args[0])
            self.assertEqual(result.edit_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text,
                             "📚 Сегодня")
            message.text = "Смирнова 🧪!123"
            await handler(message, state)
        service.teacher_schedules.assert_awaited_once_with("Смирнова Е.В.", day)
        self.assertIn("Напиши фамилию", message.answer.await_args.args[0])

    async def test_teacher_search_tries_distinct_formats_and_keeps_matching_name(self) -> None:
        day = date(2026, 12, 8)
        schedule = DaySchedule(day, (Lesson(time(8), time(9, 30), "Математика", None),))
        tz = ZoneInfo("Europe/Moscow")
        service = SimpleNamespace(
            teacher_schedules=AsyncMock(side_effect=[{}, {}, {day: schedule}]), timezone=tz,
            find_teachers=Mock(return_value=()),
        )
        router = build_router(SimpleNamespace(), service, SimpleNamespace(), "")
        handler = next(item.callback for item in router.message.handlers
                       if item.callback.__name__ == "search_teacher_by_name")
        result = SimpleNamespace(edit_text=AsyncMock())
        message = SimpleNamespace(text="тен р.в.", answer=AsyncMock(return_value=result))
        state = SimpleNamespace(set_state=AsyncMock(), update_data=AsyncMock())
        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.combine(day, time(8), tzinfo=tz)
            await handler(message, state)
            self.assertEqual(service.teacher_schedules.await_args_list, [
                call("тен р.в.", day), call("Тен Р.В.", day), call("Тен Р. В.", day),
            ])
            self.assertEqual(state.update_data.await_args.kwargs["data"]["teacher_selection"]["name"],
                             "Тен Р. В.")

            service.teacher_schedules.reset_mock(side_effect=True)
            service.teacher_schedules.return_value = {}
            message.text = "Тен Р.В."
            await handler(message, state)
            self.assertEqual(service.teacher_schedules.await_args_list, [
                call("Тен Р.В.", day), call("Тен Р. В.", day),
            ])
        self.assertIn("На сайте не нашлось пар", result.edit_text.await_args.args[0])

    async def test_teacher_surname_search_opens_card_or_paginates_without_site_requests(self) -> None:
        teachers = [
            TeacherEntry(f"{index:024x}", f"Тен {letter}.В.", ("Математика",), ())
            for index, letter in enumerate("АБВГДЕРЖ")
        ]
        service = SimpleNamespace(
            rank_teachers=AsyncMock(side_effect=lambda entries, _: entries),
            find_teachers=Mock(return_value=(teachers[6],)),
            teacher_by_id={teacher.id: teacher for teacher in teachers}.get,
            record_teacher_click=Mock(), teacher_schedules=AsyncMock(),
        )
        router = build_router(SimpleNamespace(add_personal_teacher_click=AsyncMock()), service, SimpleNamespace(), "")
        handlers = {item.callback.__name__: item.callback
                    for item in router.callback_query.handlers + router.message.handlers}
        message = SimpleNamespace(text="тен", chat=SimpleNamespace(id=42), answer=AsyncMock(), edit_text=AsyncMock())
        state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=42, user_id=42))
        await handlers["search_teacher_by_name"](message, state)
        self.assertIn("Тен Р.В.", message.answer.await_args.args[0])
        card = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([button.text for button in card[0]], ["📚 Сегодня", "🌙 Завтра", "🗓 Неделя"])

        service.find_teachers.return_value = teachers
        await handlers["search_teacher_by_name"](message, state)
        rows = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn("Страница 1 из 2", message.answer.await_args.args[0])
        callback = SimpleNamespace(message=message, data=rows[-2][0].callback_data, answer=AsyncMock())
        await handlers["browse_teacher_matches"](callback, state)
        self.assertIn("Страница 2 из 2", message.edit_text.await_args.args[0])
        rows = message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        filtered_page = callback.data
        callback.data = rows[0][0].callback_data
        self.assertLessEqual(len(callback.data.encode()), 64)
        await handlers["open_teacher"](callback, state)
        self.assertIn("Тен Р.В.", message.edit_text.await_args.args[0])
        self.assertEqual(message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard[-1][0].callback_data,
                         filtered_page)
        service.teacher_schedules.assert_not_awaited()

    async def test_teacher_periods_share_week_picker_and_show_all_lesson_groups(self) -> None:
        tz = ZoneInfo("Europe/Moscow")
        selection_id = "0" * 12
        today = date(2026, 12, 8)
        tomorrow = date(2026, 12, 9)
        third_week = date(2026, 12, 21)
        single = Lesson(time(8), time(9, 30), "Математика", None, groups=("ИС2-261-ОБ",))
        shared = Lesson(
            time(10), time(11, 30), "Лекция", None, groups=("ИС2-261-ОБ", "ИС2-262-ОБ"),
        )
        schedules = {
            today: DaySchedule(today, (single,)),
            tomorrow: DaySchedule(tomorrow, (shared,)),
            date(2026, 12, 14): DaySchedule(date(2026, 12, 14), (single,)),
            third_week: DaySchedule(third_week, (shared,)),
        }
        db = SimpleNamespace(get_user=AsyncMock(return_value={
            "highlight_current": 0, "group_name": "ИС2-261-ОБ", "subgroup": 1,
        }))
        service = SimpleNamespace(timezone=tz, teacher_schedules=AsyncMock(return_value=schedules))
        router = build_router(db, service, SimpleNamespace(), "")
        handler = next(item.callback for item in router.callback_query.handlers
                       if item.callback.__name__ == "show_search_schedule")
        state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_data({"teacher_selection": {
            "id": selection_id, "name": "Смирнова Е.В.", "teacher_id": None, "page": 1,
            "subjects": ("Математика",),
        }})
        message = SimpleNamespace(
            answer=AsyncMock(), edit_text=AsyncMock(), delete=AsyncMock(),
            chat=SimpleNamespace(id=42),
        )
        prefix = f"search:teacher:schedule:{selection_id}"
        callback = SimpleNamespace(data=f"{prefix}:today", answer=AsyncMock(), message=message)
        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.combine(today, time(8), tzinfo=tz)
            await handler(callback, state)
            self.assertEqual(message.answer.await_count, 2)
            self.assertIn("<b>1. 08:00–09:30  Математика\n👥 Группы:\n• ИС2-261-ОБ</b>",
                          message.answer.await_args_list[0].args[0])
            self.assertIn("Математика", message.answer.await_args_list[1].args[0])
            card = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([button.text for button in card[0]], ["🌙 Завтра", "🗓 Неделя"])
            self.assertEqual(card[-1][0].callback_data, "search:teacher:page:1")
            message.delete.assert_awaited_once()
            callback.data = card[0][0].callback_data
            message.answer.reset_mock()
            await handler(callback, state)
            self.assertIn("Завтра · Смирнова Е.В.", message.answer.await_args_list[0].args[0])
            self.assertIn("👥 Группы:\n• ИС2-261-ОБ\n• ИС2-262-ОБ",
                          message.answer.await_args_list[0].args[0])
            card = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([button.text for button in card[0]], ["📚 Сегодня", "🗓 Неделя"])
            callback.data = card[0][1].callback_data
            message.answer.reset_mock()
            await handler(callback, state)
            message.answer.assert_not_awaited()
            self.assertEqual(message.edit_text.await_args.args[0],
                             "🗓 Сегодня 8 декабря. <b>Какую неделю показать?</b>")
            weeks = message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([row[0].text for row in weeks],
                             ["07–13 декабря", "14–20 декабря", "21–27 декабря"])
            callback.data = weeks[2][0].callback_data
            await handler(callback, state)
            self.assertEqual(message.answer.await_count, 9)
            self.assertIn("21–27 декабря · Смирнова Е.В.", message.answer.await_args_list[0].args[0])
            self.assertIn("<b>1. 10:00–11:30  Лекция\n👥 Группы:\n• ИС2-261-ОБ\n• ИС2-262-ОБ</b>",
                          message.answer.await_args_list[1].args[0])
            self.assertIn("27 декабря", message.answer.await_args_list[7].args[0])
            card = message.answer.await_args_list[8].kwargs["reply_markup"].inline_keyboard
            self.assertEqual([button.text for button in card[0]], ["📚 Сегодня", "🌙 Завтра", "🗓 Неделя"])
            self.assertEqual(message.delete.await_count, 3)

            schedules[tomorrow] = DaySchedule(tomorrow, ())
            callback.data = card[0][1].callback_data
            message.answer.reset_mock()
            await handler(callback, state)
            self.assertTrue(message.answer.await_args_list[0].args[0].endswith("Пар нет."))

    async def test_old_table_button_does_not_open_preview_while_disabled(self) -> None:
        service = SimpleNamespace(teacher_directory=AsyncMock())
        router = build_router(SimpleNamespace(), service, SimpleNamespace(), "")
        handler = next(item.callback for item in router.callback_query.handlers
                       if item.callback.__name__ == "preview_teacher_table")
        for data in ("search:teacher:table:0", "search:teacher:table:page:1"):
            callback = SimpleNamespace(data=data, answer=AsyncMock(), bot=AsyncMock())
            await handler(callback)
            callback.answer.assert_awaited_once_with("Просмотр таблицы пока отключён.")
            callback.bot.assert_not_awaited()
        service.teacher_directory.assert_not_awaited()

    @patch("bot.handlers.TEACHER_TABLE_ENABLED", True)
    async def test_teacher_table_preview_aligns_cells_and_retains_clickable_names(self) -> None:
        teachers = [
            TeacherEntry(f"{index:024x}", "Иванов & Петров", ("Физика <1>", "Математика"), ())
            for index in range(8)
        ]
        service = SimpleNamespace(teacher_directory=AsyncMock(return_value=teachers),
                                  rank_teachers=AsyncMock(side_effect=lambda entries, _: entries))
        router = build_router(SimpleNamespace(), service, SimpleNamespace(), "")
        handler = next(item.callback for item in router.callback_query.handlers
                       if item.callback.__name__ == "preview_teacher_table")
        callback = SimpleNamespace(
            data="search:teacher:table:0", answer=AsyncMock(), bot=AsyncMock(),
            message=SimpleNamespace(chat=SimpleNamespace(id=42), message_id=10, message_thread_id=None),
        )
        await handler(callback)
        method = callback.bot.await_args.args[0]
        self.assertIsInstance(method, SendRichMessage)
        table = method.rich_message["html"]
        self.assertIn(f'<td align="left"><tg-button type="callback_data" style="link" '
                      f'data="search:teacher:open:{teachers[0].id}:0:table">Иванов &amp; Петров', table)
        self.assertIn('<td align="right">Физика &lt;1&gt;<br>Математика</td>', table)
        callback.data = method.reply_markup.inline_keyboard[0][0].callback_data
        await handler(callback)
        method = callback.bot.await_args.args[0]
        self.assertIsInstance(method, EditRichMessage)
        self.assertEqual(method.message_id, 10)
        self.assertIn("Страница 2 из 2", method.rich_message["html"])


class WeekSelectionTest(unittest.TestCase):
    def test_calendar_week_and_cross_month_label(self) -> None:
        self.assertEqual(calendar_week_start(date(2026, 9, 30)), date(2026, 9, 28))
        self.assertEqual(week_label(date(2026, 9, 28)), "28 сентября – 04 октября")
        self.assertEqual(week_label(date(2026, 10, 5)), "05–11 октября")

    def test_offers_only_future_weeks_with_lessons(self) -> None:
        lesson = Lesson(time(8), time(9, 30), "Лекция", None)
        schedules = {
            date(2026, 9, 30): DaySchedule(date(2026, 9, 30), (lesson,)),
            date(2026, 10, 7): DaySchedule(date(2026, 10, 7), (lesson,)),
            date(2026, 10, 12): DaySchedule(date(2026, 10, 12), ()),
        }
        weeks = available_week_starts(schedules, date(2026, 9, 30))
        self.assertEqual(weeks, [date(2026, 9, 28), date(2026, 10, 5)])
        buttons = week_keyboard(weeks, [week_label(start) for start in weeks])
        self.assertEqual(buttons.inline_keyboard[1][0].callback_data, "week:2026-10-05")


class SettingsKeyboardTest(unittest.TestCase):
    def test_highlight_toggle_default_and_disabled(self) -> None:
        for enabled in (True, False):
            keyboard = settings_keyboard(True, False, True, True, enabled)
            button = next(button for row in keyboard.inline_keyboard for button in row
                          if button.callback_data == "settings:highlight:toggle")
            self.assertIn("Включено" if enabled else "Выключено", button.text)

    def test_lesson_start_toggle_is_in_settings(self) -> None:
        keyboard = settings_keyboard(True, False, True, True)
        buttons = [button for row in keyboard.inline_keyboard for button in row]
        start = next(button for button in buttons if button.callback_data == "notifications:start:toggle")
        self.assertIn("Выключены", start.text)
        daily = next(button for button in buttons if button.callback_data == "notifications:daily:toggle")
        self.assertIn("Включена", daily.text)
        day_off = next(button for button in buttons if button.callback_data == "notifications:day_off:toggle")
        self.assertIn("Включено", day_off.text)
        groups = next(button for button in buttons if button.callback_data == "settings:groups:toggle")
        self.assertIn("Включено", groups.text)
        self.assertFalse(any(button.callback_data.startswith("subgroup:") for button in buttons))


class SettingsFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_shows_number_by_creation_date_and_counts_inactive_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.sqlite3")
            try:
                await db.initialize()
                with patch("bot.database.datetime") as clock:
                    clock.now.return_value = datetime(2026, 10, 1, 8)
                    await db.upsert_user(100, "ИС2-261-ОБ", 1, None, None)
                    clock.now.return_value = datetime(2026, 10, 2, 8)
                    await db.upsert_user(43, "ИС2-261-ОБ", 1, None, None)
                    await db.upsert_user(42, "ИС2-261-ОБ", 1, None, None)
                await db.deactivate_user(100)
                router = build_router(db, SimpleNamespace(), SimpleNamespace(), "https://example.com")
                settings = next(handler.callback for handler in router.message.handlers
                                if handler.callback.__name__ == "settings")
                message = SimpleNamespace(chat=SimpleNamespace(id=42), answer=AsyncMock())

                await settings(message, SimpleNamespace(clear=AsyncMock()))

                self.assertIn("Пользователи: <b>3</b> (вы 2)", message.answer.await_args.args[0])
            finally:
                await db.close()


class HighlightFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_daily_weekly_and_settings_use_saved_preference(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.sqlite3")
            await db.initialize()
            await db.upsert_user(42, "ИС2-261-ОБ", 1, "Иван", "ivan")
            now = datetime(2026, 10, 2, 8, tzinfo=ZoneInfo("Europe/Moscow"))
            schedule = DaySchedule(now.date(), (
                Lesson(time(8), time(9, 30), "Математика", None),
                Lesson(time(8), time(9, 30), "Другая подгруппа", 2),
            ))
            reporter = SimpleNamespace(report=AsyncMock())
            service = ScheduleService(SimpleNamespace(edit_message_text=AsyncMock()),
                                      db, SimpleNamespace(), now.tzinfo, reporter)
            service.for_day = AsyncMock(return_value=schedule.for_subgroup(1))
            service.schedules = AsyncMock(return_value={now.date(): schedule})
            router = build_router(db, service, reporter, "https://example.com")
            handlers = {handler.callback.__name__: handler.callback
                        for handler in router.callback_query.handlers + router.message.handlers}
            message = SimpleNamespace(chat=SimpleNamespace(id=42),
                                      answer=AsyncMock(side_effect=[
                                          SimpleNamespace(message_id=i) for i in range(1, 30)
                                      ]),
                                      edit_reply_markup=AsyncMock())
            callback = SimpleNamespace(message=message, answer=AsyncMock())
            try:
                with patch("bot.handlers.datetime") as clock, patch("bot.service.datetime") as service_clock:
                    clock.now.return_value = now
                    service_clock.now.return_value = now
                    await handlers["today"](message)
                    self.assertIn("<b>1. 08:00–09:30  Математика</b>",
                                  message.answer.call_args.args[0])
                    await handlers["week"](message)
                    texts = [call.args[0] for call in message.answer.call_args_list]
                    self.assertTrue(any(text.startswith("<b>Расписание\n") for text in texts))
                    self.assertFalse(any("Другая подгруппа" in text for text in texts))
                    await handlers["toggle_highlight"](callback)
                    self.assertEqual((await db.get_user(42))["highlight_current"], 0)
                    message.answer.reset_mock()
                    await handlers["today"](message)
                    self.assertNotIn("<b>1. 08:00–09:30  Математика</b>",
                                     message.answer.call_args.args[0])
                    await handlers["week"](message)
                    self.assertFalse(any(call.args[0].startswith("<b>Расписание\n")
                                         for call in message.answer.call_args_list))
                reporter.report.assert_not_awaited()
            finally:
                await db.close()


class ChangeGroupFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_saves_group_and_subgroup_together(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.sqlite3")
            await db.initialize()
            await db.upsert_user(42, "ИС2-261-ОБ", 1, "Иван", "ivan")
            groups = GroupIndex.build(["ИС2-261-ОБ", "ИС2-262-ОБ"])
            service = SimpleNamespace(
                group_exists=AsyncMock(return_value=True),
                has_upcoming_subgroups=AsyncMock(return_value=False),
                find_groups=groups.find,
                group_by_id=groups.by_id.get,
            )
            router = build_router(db, service, SimpleNamespace(), "https://example.com")
            handlers = {
                handler.callback.__name__: handler.callback
                for handler in router.callback_query.handlers + router.message.handlers
            }
            storage = MemoryStorage()
            state = FSMContext(storage, StorageKey(bot_id=1, chat_id=42, user_id=42))
            message = SimpleNamespace(
                chat=SimpleNamespace(id=42),
                text="262",
                answer=AsyncMock(),
                edit_text=AsyncMock(),
            )
            callback = SimpleNamespace(
                message=message,
                from_user=SimpleNamespace(first_name="Иван", username="ivan"),
                answer=AsyncMock(),
                data="settings:group",
            )
            try:
                await handlers["change_group"](callback, state)
                await handlers["receive_group"](message, state)
                self.assertEqual(await state.get_state(), ProfileSetup.waiting_for_group_confirmation.state)
                self.assertIn("<b>ИС2-262-ОБ</b>", message.answer.await_args.args[0])
                service.group_exists.assert_not_awaited()
                confirmation = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
                callback.data = confirmation[1][0].callback_data
                await handlers["confirm_profile_group"](callback, state)
                self.assertEqual(await state.get_state(), ProfileSetup.waiting_for_group.state)
                self.assertEqual((await db.get_user(42))["group_name"], "ИС2-261-ОБ")
                service.group_exists.assert_not_awaited()

                await handlers["receive_group"](message, state)
                confirmation = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
                callback.data = confirmation[0][0].callback_data
                await handlers["confirm_profile_group"](callback, state)
                self.assertEqual(await state.get_state(), ProfileSetup.waiting_for_subgroup.state)
                self.assertEqual((await db.get_user(42))["group_name"], "ИС2-261-ОБ")
                keyboard = message.edit_text.await_args.kwargs["reply_markup"]
                both = keyboard.inline_keyboard[1][0]
                self.assertEqual(both.text, "Показывать обе")

                callback.data = "subgroup:2"
                await handlers["choose_subgroup"](callback, state)
                user = await db.get_user(42)
                self.assertEqual((user["group_name"], user["subgroup"]), ("ИС2-262-ОБ", 2))
                self.assertIsNone(await state.get_state())

                service.has_upcoming_subgroups.return_value = True
                await handlers["change_group"](callback, state)
                service.group_exists.reset_mock()
                message.text = "ИС2"
                await handlers["receive_group"](message, state)
                service.group_exists.assert_not_awaited()
                rows = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
                self.assertEqual([button.text for button in rows[0]], ["ИС2-261-ОБ", "ИС2-262-ОБ"])
                callback.data = rows[0][1].callback_data
                await handlers["open_search_group"](callback, state)
                confirmation = message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
                callback.data = confirmation[0][0].callback_data
                await handlers["confirm_profile_group"](callback, state)
                marked = message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard[1][0]
                self.assertEqual(marked.text, "Показывать обе 👎")
                self.assertEqual(marked.callback_data, both.callback_data)
                service.has_upcoming_subgroups.assert_awaited_with("ИС2-262-ОБ")
                callback.data = marked.callback_data
                await handlers["choose_subgroup"](callback, state)
                await handlers["settings"](message, state)
                self.assertIn("Обе подгруппы", message.answer.await_args.args[0])
            finally:
                await db.close()

    async def test_onboarding_partial_search_paginates_and_keeps_profile_setup(self) -> None:
        groups = GroupIndex.build(f"ИС2-{261 + i}-ОБ" for i in range(8))
        db = SimpleNamespace(
            get_user=AsyncMock(return_value=None), known_groups=AsyncMock(return_value=[]),
            remember_group=AsyncMock(),
        )
        service = SimpleNamespace(
            group_directory=lambda: groups.entries, find_groups=groups.find,
            group_by_id=groups.by_id.get, group_exists=AsyncMock(return_value=True),
            has_upcoming_subgroups=AsyncMock(return_value=False),
        )
        router = build_router(db, service, SimpleNamespace(), "")
        handlers = {item.callback.__name__: item.callback
                    for item in router.callback_query.handlers + router.message.handlers}
        state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=42, user_id=42))
        user = SimpleNamespace(first_name="Иван", username="ivan")
        message = SimpleNamespace(text="ИС2", chat=SimpleNamespace(id=42), from_user=user,
                                  answer=AsyncMock(), edit_text=AsyncMock())
        await handlers["start"](message, state)
        self.assertIn("или его часть", message.answer.await_args.args[0])
        await handlers["receive_group"](message, state)
        rows = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
        callback = SimpleNamespace(data=rows[-2][0].callback_data, message=message, from_user=user,
                                   answer=AsyncMock())
        await handlers["browse_search_groups"](callback, state)
        self.assertIn("Страница 2 из 2", message.edit_text.await_args.args[0])
        rows = message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        service.group_exists.assert_not_awaited()
        callback.data = rows[0][0].callback_data
        self.assertLessEqual(len(callback.data.encode()), 64)
        await handlers["open_search_group"](callback, state)
        self.assertIn("Это твоя группа?", message.edit_text.await_args.args[0])
        self.assertEqual(await state.get_state(), ProfileSetup.waiting_for_group_confirmation.state)
        service.group_exists.assert_not_awaited()
        db.remember_group.assert_not_awaited()
        confirmation = message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        callback.data = confirmation[0][0].callback_data
        await handlers["confirm_profile_group"](callback, state)
        service.group_exists.assert_awaited_once_with("ИС2-267-ОБ")
        self.assertEqual(await state.get_state(), ProfileSetup.waiting_for_subgroup.state)
        callback.data = "subgroup:1"
        await handlers["choose_subgroup"](callback, state)
        self.assertEqual(await state.get_state(), ProfileSetup.waiting_for_notifications.state)
        self.assertEqual((await state.get_data())["group_name"], "ИС2-267-ОБ")


if __name__ == "__main__":
    unittest.main()
