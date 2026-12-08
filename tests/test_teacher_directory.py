import asyncio
import tempfile
import unittest
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from bot.database import Database
from bot.models import DaySchedule, Lesson
from bot.service import ScheduleService, ScheduleLookupBusy


class TeacherDirectoryTest(unittest.IsolatedAsyncioTestCase):
    async def test_roles_frequency_shared_lessons_and_persistent_clicks(self) -> None:
        tz = ZoneInfo("Europe/Moscow")
        today = datetime.now(tz).date()
        lecture = Lesson(time(8), time(9, 30), "Лек. Физика", None, "101", "Иванов И.И.")
        lab = Lesson(time(10), time(11, 30), "лаб. ФИЗИКА", None, "101", "Иванов И. И.")
        practice = Lesson(time(12), time(13, 30), "Пр. Физика", None, "102", "Петров П.П.")
        practice_lowercase = Lesson(time(12), time(13, 30), "пр. физика", None, "102", "Петров П.П.")
        sole_teacher = tuple(
            Lesson(time(hour), time(hour + 1), f"{kind} Математика", None, teacher="Сидоров С.С.")
            for hour, kind in ((8, "лек."), (10, "Лаб."), (12, "ПР."))
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bot.sqlite3"
            db = Database(path)
            await db.initialize()
            try:
                await db.save_schedule_cache("Группа А", {
                    today: DaySchedule(today, (lecture, lab, practice)),
                    today + timedelta(days=1): DaySchedule(today + timedelta(days=1), sole_teacher),
                })
                await db.save_schedule_cache("Группа Б", {
                    today: DaySchedule(today, (practice_lowercase,)),
                })
                new_lesson = Lesson(time(8), time(9, 30), "Физика", None, teacher="Тен Р.В.")
                client = SimpleNamespace(fetch=AsyncMock(return_value={
                    today: DaySchedule(today, (new_lesson,)),
                }))
                service = ScheduleService(None, db, client, tz, None)
                await service.refresh_teacher_directory()
                teachers = await service.teacher_directory()
                self.assertEqual([entry.name.split()[0] for entry in teachers],
                                 ["Сидоров", "Иванов", "Петров"])
                self.assertEqual([entry.subjects for entry in teachers],
                                 [("Математика",), ("Физика",), ("пр. Физика",)])
                self.assertEqual(teachers[-1].days[0].lessons[0].groups, ("Группа А", "Группа Б"))
                self.assertEqual(len(teachers[-1].days[0].lessons), 1)

                await db.upsert_user(42, "Группа Б", 1, None, None)
                self.assertEqual(await service.rank_teachers(teachers, 42),
                                 [teachers[2], teachers[0], teachers[1]])
                await db.add_personal_teacher_click(42, teachers[1].id)
                self.assertEqual(await service.rank_teachers(teachers, 42),
                                 [teachers[1], teachers[2], teachers[0]])
                self.assertEqual(await service.rank_teachers(teachers, 43), list(teachers))

                teacher_id = teachers[-1].id
                with patch.object(db, "load_cached_schedules", wraps=db.load_cached_schedules) as read:
                    service.record_teacher_click(teacher_id)
                    service.record_teacher_click(teacher_id)
                    self.assertEqual(service.find_teachers("петр")[0].id, teacher_id)
                    self.assertIs(service.teacher_by_id(teacher_id), teachers[-1])
                    self.assertIs(await service.teacher_directory(), teachers)
                    await service.refresh_teacher_directory()
                    read.assert_not_awaited()
                    self.assertEqual((await service.teacher_directory())[0].id, teacher_id)
                    await service.schedules("Группа В", force=True)
                    self.assertEqual(service.find_teachers("тен"), ())
                    await service.refresh_teacher_directory()
                    read.assert_awaited_once()
                    self.assertEqual(service.find_teachers("тен")[0].name, "Тен Р.В.")
            finally:
                await db.close()

            reopened = Database(path)
            try:
                service = ScheduleService(None, reopened, None, tz, None)
                await service.refresh_teacher_directory()
                self.assertEqual((await service.teacher_directory())[0].id, teacher_id)
                self.assertEqual(await reopened.teacher_click_counts(), {teacher_id: 2})
            finally:
                await reopened.close()

    async def test_teacher_requests_share_cache_and_bound_in_flight_fetches(self) -> None:
        tz = ZoneInfo("Europe/Moscow")
        today = datetime.now(tz).date()
        lesson = Lesson(time(8), time(9, 30), "Физика", None, teacher="Тен Р.В.")
        expected = {today: DaySchedule(today, (lesson,))}
        started = asyncio.Event()
        release = asyncio.Event()
        names = []

        async def fetch(name, start, *, days):
            names.append(name)
            if len(names) == 3:
                started.set()
            await release.wait()
            return expected if name == "Тен Р.В." else {}

        service = ScheduleService(
            None, None, SimpleNamespace(fetch_teacher=fetch), tz, None,
        )
        tasks = [asyncio.create_task(service.teacher_schedules(name, today))
                 for name in ("Тен Р.В.", "Тен Р.В.", "Нет А.А.", "Нет Б.Б.")]
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            with self.assertRaises(ScheduleLookupBusy):
                await service.teacher_schedules("Нет В.В.", today)
        finally:
            release.set()
            await asyncio.gather(*tasks)
        self.assertEqual(await service.teacher_schedules("Тен Р.В.", today), expected)
        self.assertEqual(await service.teacher_schedules("Нет А.А.", today), {})
        self.assertCountEqual(names, ["Тен Р.В.", "Нет А.А.", "Нет Б.Б."])
        for index in range(7):
            await service.teacher_schedules(f"Другой запрос {index}", today)
        with self.assertRaises(ScheduleLookupBusy):
            await service.teacher_schedules("Ещё один запрос", today)
        self.assertEqual(len(names), 10)
