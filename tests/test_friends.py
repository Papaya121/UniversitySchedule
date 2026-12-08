import sqlite3
import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, EditMessageText, SendMessage
from aiogram.types import Message, Update

from bot.database import USERS_SCHEMA, Database
from bot.handlers import build_router
from bot.keyboards import MAIN_KEYBOARD_VERSION
from bot.models import BOTH_SUBGROUPS, SUBGROUP_CHOICES, DaySchedule, Lesson


class FriendsSession(AiohttpSession):
    def __init__(self) -> None:
        super().__init__()
        self.messages: dict[int, Message] = {}
        self.answers: list[AnswerCallbackQuery] = []
        self.next_id = 100

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, AnswerCallbackQuery):
            self.answers.append(method)
            return True
        if isinstance(method, DeleteMessage):
            del self.messages[method.message_id]
            return True
        if isinstance(method, SendMessage):
            self.next_id += 1
            message_id = self.next_id
        elif isinstance(method, EditMessageText):
            message_id = method.message_id
            if message_id not in self.messages:
                raise AssertionError(f"Editing unknown message {message_id}")
        else:
            raise AssertionError(method)
        message = Message.model_validate({
            "message_id": message_id, "date": 0,
            "chat": {"id": method.chat_id, "type": "private"},
            "text": method.text, "reply_markup": method.reply_markup,
        }, context={"bot": bot})
        self.messages[message_id] = message
        return message


class FriendsFlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Database(Path(folder.name) / "test.sqlite3")
        self.addAsyncCleanup(self.db.close)
        await self.db.initialize()
        await self.db.upsert_user(42, "ИС2-261-ОБ", 1, "Иван", None)
        await self.db.set_menu_version(42, MAIN_KEYBOARD_VERSION)
        self.day = date(2026, 12, 8)
        first = Lesson(time(8), time(9, 30), "Первая пара", 1)
        second = Lesson(time(8), time(9, 30), "Вторая пара", 2)
        shared = Lesson(time(10), time(11, 30), "Лекция для всей группы", None)
        self.day_schedule = DaySchedule(self.day, (first, second, shared))
        self.service = SimpleNamespace(
            timezone=ZoneInfo("Europe/Moscow"),
            group_exists=AsyncMock(return_value=True),
            has_upcoming_subgroups=AsyncMock(return_value=True),
            for_day=AsyncMock(return_value=self.day_schedule),
            schedules=AsyncMock(return_value={
                self.day: self.day_schedule,
                date(2026, 12, 14): DaySchedule(date(2026, 12, 14), self.day_schedule.lessons),
            }),
        )
        self.session = FriendsSession()
        self.addAsyncCleanup(self.session.close)
        self.bot = Bot("123:dummy", session=self.session)
        self.dispatcher = Dispatcher()
        self.reporter = SimpleNamespace(report=AsyncMock())
        self.dispatcher.include_router(build_router(self.db, self.service, self.reporter, ""))
        self.update_id = 0

    @property
    def screen(self) -> Message:
        return next(message for message in reversed(self.session.messages.values())
                    if message.reply_markup is not None)

    async def feed(self, **payload) -> None:
        self.update_id += 1
        update = Update.model_validate({"update_id": self.update_id, **payload})
        await self.dispatcher.feed_update(self.bot, update)
        self.reporter.report.assert_not_awaited()

    async def send_text(self, text: str) -> None:
        await self.feed(message={
            "message_id": self.update_id + 1, "date": 0,
            "from": {"id": 42, "is_bot": False, "first_name": "Иван"},
            "chat": {"id": 42, "type": "private"}, "text": text,
        })

    async def press(self, label: str, *, screen: Message | None = None) -> None:
        screen = screen or self.screen
        button = next(button for row in screen.reply_markup.inline_keyboard
                      for button in row if button.text == label)
        await self.feed(callback_query={
            "id": str(self.update_id + 1), "chat_instance": "42",
            "from": {"id": 42, "is_bot": False, "first_name": "Иван"},
            "message": screen.model_dump(mode="json", exclude_none=True),
            "data": button.callback_data,
        })

    async def test_add_and_show_day_and_week_then_edit_and_delete(self) -> None:
        await self.send_text("/friends")
        await self.press("➕ Добавить друга")
        await self.send_text("  Лена  &  Ко ")
        await self.press("🎓 ИС2-261-ОБ")
        self.assertEqual(await self.db.list_friends(42), [])
        subgroup_screen = self.screen
        await self.press("Показывать обе 👎")
        await self.press("Показывать обе 👎", screen=subgroup_screen)
        self.assertIn("устарело", self.session.answers[-1].text)
        friend, = await self.db.list_friends(42)
        self.assertEqual((friend["name"], friend["subgroup"]), ("Лена & Ко", BOTH_SUBGROUPS))
        self.assertIn("Лена &amp; Ко", self.screen.text)

        await self.press("⬅️ К друзьям")
        await self.press("Лена & Ко")
        card_id = self.screen.message_id
        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.combine(self.day, time(8), self.service.timezone)
            await self.press("📚 Сегодня")
            self.service.for_day.assert_awaited_once_with("ИС2-261-ОБ", self.day, BOTH_SUBGROUPS)
            self.assertNotIn(card_id, self.session.messages)
            schedule, new_card = list(self.session.messages.values())[-2:]
            self.assertIn("<b>1. 08:00–09:30  1 п.г. Первая пара</b>", schedule.text)
            self.assertIn("<b>1. 08:00–09:30</b>  <b>2 п.г.</b> Вторая пара", schedule.text)
            self.assertIn("<b>2. 10:00–11:30  Лекция для всей группы</b>", schedule.text)
            self.assertGreater(new_card.message_id, schedule.message_id)
            self.service.for_day.return_value = DaySchedule(date(2026, 12, 9), ())
            await self.press("🌙 Завтра")
            self.service.for_day.assert_awaited_with("ИС2-261-ОБ", date(2026, 12, 9), BOTH_SUBGROUPS)
            await self.press("🗓 Неделя")
            self.assertIn("Какую неделю", self.screen.text)
            await self.press("14–20 декабря")
            self.assertEqual(self.service.schedules.await_count, 2)
            self.assertIn("Лена &amp; Ко", self.screen.text)
            week_text = "\n".join(message.text for message in self.session.messages.values()
                                  if "14 декабря" in message.text)
            self.assertIn("<b>1. 08:00–09:30  1 п.г. Первая пара</b>", week_text)
            self.assertIn("<b>1. 08:00–09:30</b>  <b>2 п.г.</b> Вторая пара", week_text)

        await self.press("✏️ Редактировать")
        await self.press("✏️ Переименовать")
        await self.send_text("Лена")
        await self.press("✏️ Редактировать")
        await self.press("🎓 Сменить группу")
        await self.send_text(" пи - 101 ")
        self.assertEqual((await self.db.get_friend(42, friend["id"]))["group_name"], "ИС2-261-ОБ")
        await self.press("2️⃣ Вторая")
        edited = await self.db.get_friend(42, friend["id"])
        self.assertEqual((edited["name"], edited["group_name"], edited["subgroup"]),
                         ("Лена", "ПИ-101", 2))
        await self.press("✏️ Редактировать")
        await self.press("🗑 Удалить")
        await self.press("Отмена")
        self.assertEqual(len(await self.db.list_friends(42)), 1)
        await self.press("🗑 Удалить")
        await self.press("🗑 Удалить")
        self.assertEqual(await self.db.list_friends(42), [])
        user = await self.db.get_user(42)
        self.assertEqual((user["group_name"], user["subgroup"]), ("ИС2-261-ОБ", 1))

    async def test_highlights_only_shared_lessons_for_a_friend_in_another_group(self) -> None:
        user_group = "ИС2-261-ОБ"
        friend_group = "ИС2-262-ОБ"
        await self.db.add_friend(42, "Маша", friend_group, BOTH_SUBGROUPS)
        tomorrow = date(2026, 12, 9)
        shared_groups = (friend_group, user_group.lower())
        self.service.for_day.return_value = DaySchedule(tomorrow, (
            Lesson(time(8), time(9, 30), "Общая лекция", None, groups=shared_groups),
            Lesson(time(8), time(9, 30), "Пара только у друга", None, groups=(friend_group,)),
            Lesson(time(10), time(11, 30), "Занятие второй подгруппы", 2, groups=shared_groups),
            Lesson(time(12), time(13, 30), "Занятие первой подгруппы", 1, groups=shared_groups),
        ))
        await self.db.toggle_show_shared_groups(42)
        await self.send_text("/friends")
        await self.press("Маша")
        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.combine(self.day, time(8), self.service.timezone)
            await self.press("🌙 Завтра")
        schedule = list(self.session.messages.values())[-2].text
        self.assertIn("<b>1. 08:00–09:30  Общая лекция</b>", schedule)
        self.assertIn("<b>1. 08:00–09:30</b>  Пара только у друга", schedule)
        self.assertIn("<b>2. 10:00–11:30</b>  <b>2 п.г.</b> Занятие второй подгруппы", schedule)
        self.assertIn("<b>3. 12:00–13:30  1 п.г. Занятие первой подгруппы</b>", schedule)
        self.assertNotIn("👥 Группы", schedule)

    async def test_blocks_own_group_and_subgroup_on_add_and_edit(self) -> None:
        group = "ИС2-261-ОБ"
        await self.send_text("/friends")
        await self.press("➕ Добавить друга")
        await self.send_text("Лена")
        await self.press(f"🎓 {group}")
        subgroup_token = self.screen.reply_markup
        await self.press("1️⃣ Первая")
        self.assertEqual(await self.db.list_friends(42), [])
        self.assertTrue(self.session.answers[-1].show_alert)
        self.assertIn("уже выбраны в твоём профиле", self.session.answers[-1].text)
        self.assertEqual(self.screen.reply_markup, subgroup_token)

        await self.press("2️⃣ Вторая")
        friend, = await self.db.list_friends(42)
        self.assertEqual(friend["subgroup"], 2)

        await self.press("✏️ Редактировать")
        await self.press("🎓 Сменить группу")
        await self.press(f"🎓 {group}")
        await self.press("1️⃣ Первая")
        self.assertTrue(self.session.answers[-1].show_alert)
        self.assertEqual((await self.db.get_friend(42, friend["id"]))["subgroup"], 2)

        await self.db.upsert_user(42, group, BOTH_SUBGROUPS, "Иван", None)
        await self.press("Показывать обе 👎")
        self.assertTrue(self.session.answers[-1].show_alert)
        await self.press("⬅️ К выбору группы")
        await self.send_text("ПИ-101")
        await self.press("Показывать обе 👎")
        edited = await self.db.get_friend(42, friend["id"])
        self.assertEqual((edited["group_name"], edited["subgroup"]), ("ПИ-101", BOTH_SUBGROUPS))

    async def test_duplicate_names_are_blocked_on_add_and_rename(self) -> None:
        await self.db.add_friend(42, "Маша Иванова", "ПИ-101", 1)
        lena_id = await self.db.add_friend(42, "Лена", "ПИ-101", 1)
        self.assertIsNotNone(await self.db.add_friend(43, "маша иванова", "ПИ-101", 1))

        await self.send_text("/friends")
        await self.press("➕ Добавить друга")
        await self.send_text("  мАША    иванова ")
        self.assertIn("с таким именем уже есть", list(self.session.messages.values())[-1].text)
        await self.send_text("Вера")
        await self.press("🎓 ИС2-261-ОБ")
        await self.db.add_friend(42, "вера", "ПИ-101", 1)
        await self.press("2️⃣ Вторая")
        self.assertIn("с таким именем уже есть", self.screen.text)
        self.assertEqual(len(await self.db.list_friends(42)), 3)

        await self.press("⬅️ К друзьям")
        await self.press("Лена")
        await self.press("✏️ Редактировать")
        await self.press("✏️ Переименовать")
        await self.send_text("МАША ИВАНОВА")
        self.assertIn("с таким именем уже есть", list(self.session.messages.values())[-1].text)
        self.assertEqual((await self.db.get_friend(42, lena_id))["name"], "Лена")
        await self.send_text("ЛЕНА")
        self.assertEqual((await self.db.get_friend(42, lena_id))["name"], "ЛЕНА")


class FriendsDatabaseTest(unittest.IsolatedAsyncioTestCase):
    async def test_migration_preserves_400_profiles_and_friend_data_is_private(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "legacy.sqlite3"
            legacy = sqlite3.connect(path)
            with legacy:
                legacy.execute(USERS_SCHEMA.replace(str(SUBGROUP_CHOICES), "(1, 2)"))
                legacy.executemany("""
                    INSERT INTO users (chat_id, group_name, subgroup, first_name, active,
                                       highlight_current, menu_version, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, '2026-09-04', '2026-09-05')
                """, [
                    (i, "ИС2-261-ОБ", 1 + i % 2, f"Студент {i}", i % 2, i % 2, i % 5)
                    for i in range(1, 401)
                ])
                users_before = legacy.execute("SELECT * FROM users ORDER BY chat_id").fetchall()
            legacy.close()
            db = Database(path)
            try:
                await db.initialize()
                friend_id = await db.add_friend(1, "Лена", "ПИ-101", BOTH_SUBGROUPS)
                await db.initialize()
                self.assertEqual([tuple(user) for user in await db.all_users()], users_before)
                self.assertEqual(await db.list_friends(2), [])
                self.assertIsNone(await db.get_friend(2, friend_id))
                await db.rename_friend(2, friend_id, "Анна")
                await db.change_friend_group(2, friend_id, "ПИ-102", 2)
                await db.delete_friend(2, friend_id)
                saved = await db.get_friend(1, friend_id)
                self.assertEqual((saved["name"], saved["group_name"], saved["subgroup"]),
                                 ("Лена", "ПИ-101", BOTH_SUBGROUPS))
            finally:
                await db.close()
