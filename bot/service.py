import asyncio
import hashlib
import html
import json
import logging
from collections import Counter, OrderedDict, deque
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime, time, timedelta
from itertools import islice
from time import monotonic
from typing import Literal

import httpx
from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.types import Message

from bot.database import Database
from bot.error_reporter import ErrorReporter, is_message_not_modified
from bot.formatters import (
    format_change, format_lesson_subject, format_new_schedule_period, format_schedule,
    format_shared_groups,
)
from bot.group_directory import GroupEntry, GroupIndex
from bot.models import BOTH_SUBGROUPS, SUBGROUP_CHOICES, DaySchedule, Lesson
from bot.schedule_client import ScheduleClient
from bot.teacher_directory import TeacherEntry, TeacherIndex, build_teacher_directory

logger = logging.getLogger(__name__)


class SuspiciousEmptyScheduleError(RuntimeError):
    """The website returned an all-empty window that was rejected by the guard."""


class ScheduleLookupBusy(RuntimeError):
    """The schedule search request limit was reached."""


SearchKind = Literal["teacher", "group"]
SearchCacheKey = tuple[SearchKind, str, date]


def morning_delivery_time(
    schedule: DaySchedule, default_time: time, timezone
) -> datetime:
    """Return min(default time, 90 minutes before the first lesson)."""
    default_at = datetime.combine(schedule.day, default_time, tzinfo=timezone)
    if not schedule.lessons:
        return default_at
    first_start = min(lesson.starts_at for lesson in schedule.lessons)
    before_first = datetime.combine(schedule.day, first_start, tzinfo=timezone) - timedelta(
        minutes=90
    )
    return min(default_at, before_first)


class ScheduleService:
    def __init__(
        self, bot: Bot, database: Database, client: ScheduleClient, timezone,
        error_reporter: ErrorReporter, morning_time: time = time(9, 0),
        admin_ids: set[int] | None = None,
    ) -> None:
        self.bot = bot
        self.db = database
        self.client = client
        self.timezone = timezone
        self.error_reporter = error_reporter
        self.morning_time = morning_time
        self.admin_ids = admin_ids or set()
        self._cache: dict[str, dict[date, DaySchedule]] = {}
        self._cache_at: dict[str, datetime] = {}
        self._fetch_lock = asyncio.Lock()
        self._today_locks: dict[int, asyncio.Lock] = {}
        self._teacher_index = TeacherIndex((), {}, (), {})
        self._teacher_index_lock = asyncio.Lock()
        self._teacher_index_date: date | None = None
        self._teacher_index_dirty = True
        self._teacher_clicks: Counter[str] = Counter()
        self._group_index = GroupIndex((), {}, ())
        self._group_index_lock = asyncio.Lock()
        self._group_clicks: Counter[str] = Counter()
        self._search_schedule_cache: OrderedDict[
            SearchCacheKey, tuple[float, dict[date, DaySchedule]],
        ] = OrderedDict()
        self._search_schedule_fetches: dict[SearchCacheKey, asyncio.Task[dict[date, DaySchedule]]] = {}
        self._search_schedule_fetch_times: deque[float] = deque()

    async def send_today(self, message: Message, schedule: DaySchedule, user) -> None:
        await self._send_tracked_today(message.chat.id, schedule, user, message.answer)

    async def _send_tracked_today(
        self, chat_id: int, schedule: DaySchedule, user,
        send: Callable[[str], Awaitable[Message | None]], prefix: str = "",
    ) -> bool:
        async with self._today_locks.setdefault(chat_id, asyncio.Lock()):
            # Save the displayed snapshot: timer edits must only change formatting.
            show_shared_groups = bool(user["show_shared_groups"])
            show_subgroups = user["subgroup"] == BOTH_SUBGROUPS
            payload = json.dumps({
                "prefix": prefix,
                "show_shared_groups": show_shared_groups,
                "show_subgroups": show_subgroups,
                "lessons": [
                    {"starts_at": lesson.starts_at.isoformat(),
                     "ends_at": lesson.ends_at.isoformat(),
                     "subject": lesson.subject, "subgroup": lesson.subgroup,
                     "room": lesson.room, "teacher": lesson.teacher,
                     "groups": lesson.groups}
                    for lesson in schedule.lessons
                ],
            }, ensure_ascii=False)
            plain = prefix + format_schedule(
                schedule, "Сегодня", show_shared_groups, show_subgroups=show_subgroups
            )
            text = prefix + format_schedule(
                schedule, "Сегодня", show_shared_groups,
                now=datetime.now(self.timezone),
                highlight_current=bool(user["highlight_current"]),
                show_subgroups=show_subgroups,
            )
            sent = await send(text)
            if sent is None:
                return False
            await self.db.save_today_message(
                chat_id, sent.message_id, schedule.day, payload, plain, text
            )
            await self._refresh_today_messages(chat_id)
            return True

    async def refresh_today_messages(self, chat_id: int | None = None) -> None:
        chats = [chat_id] if chat_id is not None else [
            row["chat_id"] for row in await self.db.today_messages()
        ]
        for target in chats:
            async with self._today_locks.setdefault(target, asyncio.Lock()):
                try:
                    await self._refresh_today_messages(target)
                except Exception as error:
                    await self.error_reporter.report(
                        f"Обновление выделения расписания пользователя {target}", error
                    )

    async def _refresh_today_messages(self, chat_id: int) -> None:
        if chat_id not in self.admin_ids and await self.db.access_mode() == "maintenance":
            return
        user = await self.db.get_user(chat_id)
        if not user or not user["active"]:
            return
        now = datetime.now(self.timezone)
        for record in await self.db.today_messages(chat_id):
            day = date.fromisoformat(record["day"])
            expired = not record["is_latest"] or day != now.date()
            text = record["plain_text"]
            if not expired and user["highlight_current"]:
                payload = json.loads(record["payload"])
                schedule = DaySchedule(day, tuple(
                    Lesson(**{**item,
                              "starts_at": time.fromisoformat(item["starts_at"]),
                              "ends_at": time.fromisoformat(item["ends_at"]),
                              "groups": tuple(item["groups"])})
                    for item in payload["lessons"]
                ))
                text = payload.get("prefix", "") + format_schedule(
                    schedule, "Сегодня", payload["show_shared_groups"], now=now,
                    show_subgroups=payload.get("show_subgroups", False),
                )
            if text != record["last_text"]:
                try:
                    await self.bot.edit_message_text(
                        text=text, chat_id=chat_id, message_id=record["message_id"]
                    )
                except TelegramBadRequest as error:
                    if any(reason in str(error).lower() for reason in (
                        "message to edit not found", "message can't be edited",
                        "message_id_invalid",
                    )):
                        await self.db.forget_today_message(chat_id, record["message_id"])
                        continue
                    if not is_message_not_modified(error):
                        await self.error_reporter.report("Редактирование расписания «Сегодня»", error)
                        continue
                except TelegramForbiddenError:
                    await self.db.deactivate_user(chat_id)
                    for stored in await self.db.today_messages(chat_id):
                        await self.db.forget_today_message(chat_id, stored["message_id"])
                    return
                except (TelegramNetworkError, TelegramRetryAfter):
                    # Retain both new and old messages so the next tick retries cleanup.
                    continue
                await self.db.update_today_message_text(chat_id, record["message_id"], text)
            if expired:
                await self.db.forget_today_message(chat_id, record["message_id"])

    async def schedules(
        self, group_name: str, force: bool = False, allow_stale: bool = False
    ) -> dict[date, DaySchedule]:
        now = datetime.now(self.timezone)
        if allow_stale and group_name in self._cache:
            return self._cache[group_name]
        cached_at = self._cache_at.get(group_name)
        if not force and cached_at and now - cached_at < timedelta(minutes=5):
            return self._cache[group_name]
        async with self._fetch_lock:
            now = datetime.now(self.timezone)
            cached_at = self._cache_at.get(group_name)
            if not force and cached_at and now - cached_at < timedelta(minutes=5):
                return self._cache[group_name]
            # Keep the current calendar week available, including days before today,
            # while retaining the 14-day lookahead used by notifications.
            week_start = now.date() - timedelta(days=now.date().weekday())
            candidate = await self.client.fetch(
                group_name, week_start, days=(now.date() - week_start).days + 14
            )
            candidate_days = sorted(candidate)
            range_start = candidate_days[0] if candidate_days else now.date()
            range_end = candidate_days[-1] if candidate_days else now.date() + timedelta(days=13)
            all_days_empty = not candidate or all(
                not schedule.lessons for schedule in candidate.values()
            )
            previously_had_lessons = await self.db.had_lessons_between(
                group_name, range_start, range_end
            )
            if all_days_empty and previously_had_lessons:
                first_alert = await self.db.start_empty_schedule_incident(group_name)
                if first_alert:
                    alert_delivered = await self.error_reporter.notify_admins(
                        "🛡 <b>Защита расписания сработала</b>\n\n"
                        f"Группа: <b>{html.escape(group_name)}</b>\n"
                        f"Период: <b>{range_start:%d.%m.%Y}–{range_end:%d.%m.%Y}</b>\n\n"
                        "Сайт ВГЛТУ вернул только дни без пар, хотя раньше на этих "
                        "датах были занятия. Обновление отклонено, сохранена последняя "
                        "корректная версия."
                    )
                    if not alert_delivered:
                        await self.db.release_empty_schedule_incident(group_name)
                cached = self._cache.get(group_name)
                if cached is None:
                    cached = await self.db.load_schedule_cache(group_name)
                if cached:
                    self._cache[group_name] = cached
                    self._cache_at[group_name] = now
                    return cached
                raise SuspiciousEmptyScheduleError(
                    f"All-empty schedule rejected for {group_name}"
                )

            recovered = await self.db.resolve_empty_schedule_incident(group_name)
            if recovered:
                await self.error_reporter.notify_admins(
                    "✅ <b>Расписание снова доступно</b>\n\n"
                    f"Группа <b>{html.escape(group_name)}</b>: сайт вернул корректные "
                    "данные, автоматические обновления возобновлены."
                )
            await self.db.save_schedule_cache(group_name, candidate)
            if self._cache.get(group_name) != candidate:
                self._teacher_index_dirty = True
            self._cache[group_name] = candidate
            self._cache_at[group_name] = now
            return self._cache[group_name]

    async def for_day(
        self, group_name: str, day: date, subgroup: int, force: bool = False,
        allow_stale: bool = False,
    ) -> DaySchedule:
        schedules = await self.schedules(
            group_name, force=force, allow_stale=allow_stale
        )
        return schedules.get(day, DaySchedule(day, ())).for_subgroup(subgroup)

    async def group_exists(self, group_name: str) -> bool:
        today = datetime.now(self.timezone).date()
        academic_year = today.year if today.month >= 9 else today.year - 1
        year_start = date(academic_year, 9, 1)
        if await self.db.has_cached_group_lessons(group_name, year_start):
            return True
        return await self.client.group_exists(group_name, today)

    async def has_upcoming_subgroups(self, group_name: str) -> bool:
        schedules = await self.schedules(group_name)
        today = datetime.now(self.timezone).date()
        teaching_days = (
            schedules[day] for day in sorted(schedules)
            if day >= today and schedules[day].lessons
        )
        return any(
            lesson.subgroup is not None
            for schedule in islice(teaching_days, 7)
            for lesson in schedule.lessons
        )

    async def teacher_directory(self) -> tuple[TeacherEntry, ...]:
        return self._teacher_index.entries

    async def rank_teachers(self, entries: Sequence[TeacherEntry], chat_id: int) -> list[TeacherEntry]:
        clicks = await self.db.personal_teacher_clicks(chat_id)
        user = await self.db.get_user(chat_id)
        own = set()
        if user:
            group = user["group_name"].casefold()
            subgroup = user["subgroup"]
            subgroups = (None, 1, 2) if subgroup == BOTH_SUBGROUPS else (None, subgroup)
            for value in subgroups:
                own.update(self._teacher_index.group_teachers.get((group, value), ()))
        return sorted(entries, key=lambda teacher: (
            -clicks.get(teacher.id, 0), teacher.id not in own,
        ))

    def teacher_by_id(self, teacher_id: str) -> TeacherEntry | None:
        return self._teacher_index.by_id.get(teacher_id)

    def find_teachers(self, query: str) -> tuple[TeacherEntry, ...]:
        return self._teacher_index.find(query)

    def record_teacher_click(self, teacher_id: str) -> None:
        self._teacher_clicks[teacher_id] += 1

    def group_directory(self) -> tuple[GroupEntry, ...]:
        return self._group_index.entries

    def group_by_id(self, group_id: str) -> GroupEntry | None:
        return self._group_index.by_id.get(group_id)

    def find_groups(self, query: str) -> tuple[GroupEntry, ...]:
        return self._group_index.find(query)

    def record_group_click(self, group_name: str) -> None:
        self._group_clicks[group_name] += 1

    async def _flush_search_clicks(
        self, counts: Counter[str], save: Callable[[dict[str, int]], Awaitable[None]],
    ) -> bool:
        if not counts:
            return False
        pending = counts.copy()
        counts.clear()
        try:
            await save(pending)
        except BaseException:
            counts.update(pending)
            raise
        return True

    async def refresh_teacher_directory(self) -> None:
        async with self._teacher_index_lock:
            today = datetime.now(self.timezone).date()
            rebuild = self._teacher_index_dirty or today != self._teacher_index_date
            try:
                clicks_changed = await self._flush_search_clicks(
                    self._teacher_clicks, self.db.add_teacher_clicks,
                )
                if not rebuild and not clicks_changed:
                    return
                entries = self._teacher_index.entries
                if rebuild:
                    self._teacher_index_dirty = False
                    week_start = today - timedelta(days=today.weekday())
                    schedules = await self.db.load_cached_schedules(
                        week_start, today + timedelta(days=13),
                    )
                    entries = await asyncio.to_thread(build_teacher_directory, schedules)
                clicks = await self.db.teacher_click_counts()
                self._teacher_index = await asyncio.to_thread(TeacherIndex.build, entries, clicks)
                self._teacher_index_date = today
            except Exception:
                self._teacher_index_dirty = True
                logger.exception("Could not refresh the teacher directory")

    async def refresh_search_catalogs(self) -> None:
        await self.refresh_teacher_directory()
        async with self._group_index_lock:
            try:
                await self._flush_search_clicks(self._group_clicks, self.db.add_group_clicks)
                self._group_index = GroupIndex.build(await self.db.group_search_names())
            except Exception:
                logger.exception("Could not refresh the group directory")

    async def close_schedule_search(self) -> None:
        for lock, counts, save in (
            (self._teacher_index_lock, self._teacher_clicks, self.db.add_teacher_clicks),
            (self._group_index_lock, self._group_clicks, self.db.add_group_clicks),
        ):
            async with lock:
                try:
                    await self._flush_search_clicks(counts, save)
                except Exception:
                    logger.exception("Could not save search clicks during shutdown")
        fetches = list(self._search_schedule_fetches.values())
        for task in fetches:
            task.cancel()
        await asyncio.gather(*fetches, return_exceptions=True)

    async def teacher_schedules(
        self, name: str, today: date, *, cached_teacher_id: str | None = None,
    ) -> dict[date, DaySchedule]:
        entry = self.teacher_by_id(cached_teacher_id) if cached_teacher_id else None
        fallback = {day.day: day for day in entry.days} if entry else {}
        try:
            schedules = await self._get_search_window("teacher", name, today)
        except (httpx.HTTPError, asyncio.TimeoutError, ScheduleLookupBusy):
            if fallback:
                return fallback
            raise
        if any(schedule.lessons for schedule in schedules.values()):
            return schedules
        return fallback or schedules

    async def group_search_schedules(self, name: str, today: date) -> dict[date, DaySchedule]:
        cached_at = self._cache_at.get(name)
        now = datetime.now(self.timezone)
        if cached_at and cached_at.date() == today and now - cached_at < timedelta(minutes=5):
            return self._cache[name]
        try:
            return await self._get_search_window("group", name, today)
        except (httpx.HTTPError, asyncio.TimeoutError, ScheduleLookupBusy):
            cached = self._cache.get(name) or await self.db.load_schedule_cache(name)
            if cached:
                return cached
            raise

    async def _get_search_window(
        self, kind: SearchKind, name: str, today: date,
    ) -> dict[date, DaySchedule]:
        key = (kind, name, today)
        now = monotonic()
        cached = self._search_schedule_cache.get(key)
        if cached and cached[0] > now:
            self._search_schedule_cache.move_to_end(key)
            return cached[1]
        task = self._search_schedule_fetches.get(key)
        if task is None:
            times = self._search_schedule_fetch_times
            while times and now - times[0] >= 15:
                times.popleft()
            if len(self._search_schedule_fetches) >= 3 or len(times) >= 10:
                raise ScheduleLookupBusy
            times.append(now)
            task = asyncio.create_task(self._fetch_search_window(key))
            self._search_schedule_fetches[key] = task
            task.add_done_callback(lambda finished: self._finish_search_fetch(key, finished))
        return await asyncio.shield(task)

    def _finish_search_fetch(
        self, key: SearchCacheKey, task: asyncio.Task[dict[date, DaySchedule]],
    ) -> None:
        self._search_schedule_fetches.pop(key, None)
        if not task.cancelled():
            task.exception()

    async def _fetch_search_window(self, key: SearchCacheKey) -> dict[date, DaySchedule]:
        kind, name, today = key
        week_start = today - timedelta(days=today.weekday())
        fetch = self.client.fetch_teacher if kind == "teacher" else self.client.fetch
        schedules = await fetch(name, week_start, days=(today - week_start).days + 14)
        ttl = 300 if any(schedule.lessons for schedule in schedules.values()) else 90
        self._search_schedule_cache[key] = (monotonic() + ttl, schedules)
        self._search_schedule_cache.move_to_end(key)
        if len(self._search_schedule_cache) > 384:
            self._search_schedule_cache.popitem(last=False)
        return schedules

    @staticmethod
    def fingerprint(schedule: DaySchedule) -> str:
        value = json.dumps(
            [lesson.fingerprint() for lesson in schedule.lessons],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(value.encode()).hexdigest()

    @staticmethod
    def legacy_fingerprint(schedule: DaySchedule) -> str:
        value = json.dumps(
            [lesson.legacy_fingerprint() for lesson in schedule.lessons],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(value.encode()).hexdigest()

    async def check_changes(self, notify: bool = True) -> None:
        """Compare a 14-day window and notify only affected subgroups."""
        try:
            now = datetime.now(self.timezone)
            for group_name in await self.db.active_groups():
                try:
                    previous_cache = await self.db.load_schedule_cache(group_name)
                    schedules = await self.schedules(group_name, force=True)
                except SuspiciousEmptyScheduleError:
                    continue
                except Exception as error:
                    await self.error_reporter.report(
                        f"Проверка изменений расписания группы {group_name}", error
                    )
                    continue
                established_schedule = await self.db.has_snapshots(group_name)
                migration_pending = not await self.db.fingerprint_v2_ready(group_name)
                newly_added: dict[int, list[date]] = {subgroup: [] for subgroup in SUBGROUP_CHOICES}
                for day in sorted(x for x in schedules if x >= now.date()):
                    for subgroup in SUBGROUP_CHOICES:
                        filtered = schedules[day].for_subgroup(subgroup)
                        fingerprint = self.fingerprint(filtered)
                        lesson_count = len(filtered.lessons)
                        previous = await self.db.snapshot_record(
                            group_name, day, subgroup
                        )
                        await self.db.save_snapshot(
                            group_name, day, subgroup, fingerprint, lesson_count
                        )
                        # Rebaseline once after upgrading the fingerprint format.
                        # A deployment must never notify every subscriber about
                        # representation-only differences in cached lessons.
                        if migration_pending or not notify:
                            continue
                        # The first observation is a baseline, not a change.
                        if previous is None:
                            if established_schedule and lesson_count > 0:
                                newly_added[subgroup].append(day)
                            continue
                        if previous["lesson_count"] == 0 and lesson_count > 0:
                            newly_added[subgroup].append(day)
                        else:
                            prior = previous_cache.get(day)
                            prior_filtered = prior.for_subgroup(subgroup) if prior else None
                            same_content_in_cache = (
                                prior_filtered is not None
                                and previous["fingerprint"] == self.legacy_fingerprint(prior_filtered)
                                and self.fingerprint(prior_filtered) == fingerprint
                            )
                            if previous["fingerprint"] in (
                                fingerprint, self.legacy_fingerprint(filtered)
                            ) or same_content_in_cache:
                                continue
                            await self.broadcast_schedule_change(group_name, subgroup, filtered)
                for subgroup, days in newly_added.items():
                    if days:
                        await self.broadcast(
                            group_name, subgroup, format_new_schedule_period(days)
                        )
                if migration_pending:
                    await self.db.mark_fingerprint_v2_ready(group_name)
        except Exception as error:
            await self.error_reporter.report("Проверка изменений расписания", error)

    async def send_morning(self) -> None:
        now = datetime.now(self.timezone)
        today = now.date()
        try:
            for user in await self.db.active_users():
                if not user["daily_schedule_notifications"]:
                    continue
                schedule = await self.for_day(
                    user["group_name"], today, user["subgroup"], allow_stale=True
                )
                if not schedule.lessons and not user["day_off_notifications"]:
                    continue
                delivery_at = morning_delivery_time(
                    schedule, self.morning_time, self.timezone
                )
                if now < delivery_at:
                    continue
                if await self.db.claim_delivery(user["chat_id"], "morning", today):
                    sent = await self._send_tracked_today(
                        user["chat_id"], schedule, user,
                        lambda text: self._safe_send_message(user["chat_id"], text),
                        prefix="☀️ Доброе утро!\n\n",
                    )
                    if not sent:
                        await self.db.release_delivery(user["chat_id"], "morning", today)
        except SuspiciousEmptyScheduleError:
            return
        except Exception as error:
            await self.error_reporter.report("Утренняя рассылка", error)

    async def send_tomorrow_after_last_lesson(self) -> None:
        now = datetime.now(self.timezone)
        today = now.date()
        tomorrow = today + timedelta(days=1)
        try:
            for user in await self.db.active_users():
                if not user["daily_schedule_notifications"]:
                    continue
                current = await self.for_day(user["group_name"], today, user["subgroup"])
                last_end = max((x.ends_at for x in current.lessons), default=time(20, 10))
                if now.time().replace(second=0, microsecond=0) < last_end:
                    continue
                if await self.db.claim_delivery(user["chat_id"], "tomorrow", today):
                    schedule = await self.for_day(user["group_name"], tomorrow, user["subgroup"])
                    sent = await self.safe_send(
                        user["chat_id"],
                        "✨ Учебный день закончен!\n\n" + format_schedule(
                            schedule, "Завтра", bool(user["show_shared_groups"]),
                            show_subgroups=user["subgroup"] == BOTH_SUBGROUPS,
                        ),
                    )
                    if not sent:
                        await self.db.release_delivery(user["chat_id"], "tomorrow", today)
        except SuspiciousEmptyScheduleError:
            return
        except Exception as error:
            await self.error_reporter.report("Рассылка расписания на завтра", error)

    async def send_next_lesson(self) -> None:
        """At lesson end, show the next lesson to users who enabled reminders."""
        now = datetime.now(self.timezone)
        current_minute = now.time().replace(second=0, microsecond=0)
        try:
            for user in await self.db.active_users():
                if not user["next_lesson_notifications"]:
                    continue
                schedule = await self.for_day(user["group_name"], now.date(), user["subgroup"])
                ended = next(
                    (lesson for lesson in schedule.lessons if lesson.ends_at == current_minute),
                    None,
                )
                if not ended:
                    continue
                upcoming = [
                    lesson for lesson in schedule.lessons if lesson.starts_at >= ended.ends_at
                ]
                if not upcoming:
                    continue
                show_subgroups = user["subgroup"] == BOTH_SUBGROUPS
                following = upcoming[:1]
                if show_subgroups:
                    next_start = min(lesson.starts_at for lesson in upcoming)
                    following = [lesson for lesson in upcoming if lesson.starts_at == next_start]
                kind = f"next_lesson:{ended.ends_at:%H%M}"
                if not await self.db.claim_delivery(user["chat_id"], kind, now.date()):
                    continue
                message = (
                    "🔔 <b>Пара закончилась!</b>\n\n"
                    f"Следующая в <b>{following[0].starts_at:%H:%M}</b>:\n"
                ) + "\n\n".join(
                    self._reminder_lesson(lesson, user, bold_subject=True)
                    for lesson in following
                )
                sent = await self.safe_send(user["chat_id"], message)
                if not sent:
                    await self.db.release_delivery(user["chat_id"], kind, now.date())
        except SuspiciousEmptyScheduleError:
            return
        except Exception as error:
            await self.error_reporter.report("Уведомления о следующей паре", error)

    async def send_lesson_start(self) -> None:
        now = datetime.now(self.timezone)
        current_minute = now.time().replace(second=0, microsecond=0)
        try:
            for user in await self.db.active_users():
                if not user["lesson_start_notifications"]:
                    continue
                schedule = await self.for_day(
                    user["group_name"], now.date(), user["subgroup"]
                )
                for index, lesson in enumerate(schedule.lessons):
                    if lesson.starts_at != current_minute:
                        continue
                    kind = f"lesson_start:{current_minute:%H%M}:{index}"
                    if not await self.db.claim_delivery(user["chat_id"], kind, now.date()):
                        continue
                    message = (
                        "🔔 <b>Пара началась!</b>\n\n"
                        f"<b>{lesson.starts_at:%H:%M}–{lesson.ends_at:%H:%M}</b>  "
                    ) + self._reminder_lesson(lesson, user)
                    if not await self.safe_send(user["chat_id"], message):
                        await self.db.release_delivery(
                            user["chat_id"], kind, now.date()
                        )
        except SuspiciousEmptyScheduleError:
            return
        except Exception as error:
            await self.error_reporter.report("Уведомления о начале пары", error)

    @staticmethod
    def _reminder_lesson(lesson: Lesson, user, *, bold_subject: bool = False) -> str:
        lines = [format_lesson_subject(
            lesson, user["subgroup"] == BOTH_SUBGROUPS, bold_subject=bold_subject,
        )]
        group_text = format_shared_groups(lesson, bool(user["show_shared_groups"]))
        if group_text:
            lines.append(group_text)
        details = []
        if lesson.room:
            details.append(f"📍 {html.escape(lesson.room)}")
        if lesson.teacher:
            details.append(f"👤 {html.escape(lesson.teacher)}")
        if details:
            lines.append(" · ".join(details))
        return "\n".join(lines)

    async def broadcast(self, group_name: str, subgroup: int, text: str) -> None:
        for user in await self.db.active_users(subgroup, group_name):
            await self.safe_send(user["chat_id"], text)

    async def broadcast_schedule_change(
        self, group_name: str, subgroup: int, schedule: DaySchedule
    ) -> None:
        for user in await self.db.active_users(subgroup, group_name):
            await self.safe_send(
                user["chat_id"],
                format_change(
                    schedule, bool(user["show_shared_groups"]),
                    show_subgroups=subgroup == BOTH_SUBGROUPS,
                ),
            )

    async def safe_send(self, chat_id: int, text: str) -> bool:
        return await self._safe_send_message(chat_id, text) is not None

    async def _safe_send_message(self, chat_id: int, text: str) -> Message | None:
        if chat_id not in self.admin_ids and await self.db.access_mode() == "maintenance":
            return None
        try:
            return await self.bot.send_message(chat_id, text)
        except TelegramRetryAfter as error:
            await asyncio.sleep(error.retry_after)
            if chat_id not in self.admin_ids and await self.db.access_mode() == "maintenance":
                return None
            try:
                return await self.bot.send_message(chat_id, text)
            except Exception as retry_error:
                await self.error_reporter.report(
                    f"Повторная отправка Telegram-сообщения пользователю {chat_id}", retry_error
                )
                return None
        except TelegramForbiddenError:
            await self.db.deactivate_user(chat_id)
            return None
        except TelegramBadRequest as error:
            await self.error_reporter.report(
                f"Telegram отклонил сообщение пользователю {chat_id}", error
            )
            return None
        except TelegramNetworkError as error:
            await self.error_reporter.report(
                f"Сетевая ошибка отправки пользователю {chat_id}", error
            )
            return None
