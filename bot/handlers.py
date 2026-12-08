import asyncio
import html
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, TypeVar
from uuid import uuid4
from weakref import WeakValueDictionary

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNotFound
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import (
    CallbackQuery, ErrorEvent, InlineKeyboardButton, InlineKeyboardMarkup, Message, TelegramObject,
)

from bot.database import Database, DuplicateFriendNameError
from bot.error_reporter import ErrorReporter, is_message_not_modified
from bot.formatters import (
    EMPTY_SCHEDULE_TEXT, MONTHS, format_schedule, format_search_details, format_teacher_table,
    human_date,
)
from bot.group_directory import COMPLETE_GROUP_NAME, GroupEntry, group_search_key, normalize_group
from bot.keyboards import (
    FRIENDS_BUTTON,
    MAIN_KEYBOARD_VERSION,
    SEARCH_BUTTON,
    SEARCH_RESULTS_PER_PAGE,
    TEACHER_TABLE_ENABLED,
    donation_keyboard,
    group_confirmation_keyboard,
    group_directory_keyboard,
    group_keyboard,
    main_keyboard,
    notification_choice_keyboard,
    search_details_keyboard,
    search_keyboard,
    settings_keyboard,
    subgroup_keyboard,
    teacher_directory_keyboard,
    week_keyboard,
)
from bot.models import BOTH_SUBGROUPS, SUBGROUP_CHOICES, DaySchedule
from bot.rich_messages import EditRichMessage, SendRichMessage
from bot.schedule_client import GROUP_RE
from bot.service import ScheduleLookupBusy, ScheduleService, SearchKind
from bot.teacher_directory import TeacherEntry, teacher_name_variants, teacher_search_key

logger = logging.getLogger(__name__)

SEARCH_MENU_TEXT = (
    "🔍 <b>Поиск расписания</b>\n\n"
    "<b>По преподавателям</b> — выбери преподавателя из списка или найди его по имени.\n"
    "<b>По группе</b> — выбери группу из списка или найди её по названию."
)
TEACHER_SEARCH_HINT = (
    "Напиши фамилию, например <code>Тен</code>.\n"
    "Если в списке нет нужного преподавателя, введи фамилию с инициалами, например <code>Тен Р.В.</code>."
)
GROUP_SEARCH_HINT = "Напиши название группы или его часть, например <code>ИС2-261-ОБ</code> или <code>261</code>."
SEARCH_EMPTY_SCHEDULE_TEXT = "Пар нет."
FRIENDS_PER_PAGE = 12
DUPLICATE_FRIEND_NAME_TEXT = "Друг с таким именем уже есть. Отправь другое имя."


class ProfileSetup(StatesGroup):
    waiting_for_group = State()
    waiting_for_group_confirmation = State()
    checking_group = State()
    waiting_for_subgroup = State()
    waiting_for_notifications = State()


class TeacherSearch(StatesGroup):
    waiting_for_name = State()


class GroupSearch(StatesGroup):
    waiting_for_name = State()


class FriendsMenu(StatesGroup):
    browsing = State()
    waiting_for_text = State()


SEARCH_AND_FRIENDS_STATES = (
    TeacherSearch.waiting_for_name.state, GroupSearch.waiting_for_name.state,
    *FriendsMenu.__all_states_names__,
)
DirectoryItem = TypeVar("DirectoryItem")


@dataclass(frozen=True)
class WeekView:
    title: str
    highlight_current: bool = True
    show_shared_groups: bool = True
    subgroup: int = BOTH_SUBGROUPS
    include_single_group: bool = False
    empty_text: str = EMPTY_SCHEDULE_TEXT
    highlight_for: tuple[str, int] | None = None
    schedule_group: str | None = None

    @classmethod
    def for_profile(cls, user) -> "WeekView":
        return cls(
            user["group_name"], highlight_current=bool(user["highlight_current"]),
            show_shared_groups=bool(user["show_shared_groups"]), subgroup=user["subgroup"],
        )


class MenuRefreshMiddleware(BaseMiddleware):
    def __init__(self, db: Database, reporter: ErrorReporter) -> None:
        self.db = db
        self.reporter = reporter

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message):
            user = await self.db.get_user(event.chat.id)
            if user and await self.db.claim_menu_refresh(
                event.chat.id, MAIN_KEYBOARD_VERSION
            ):
                try:
                    parts = (event.text or "").split(maxsplit=1)
                    command = parts[0].split("@", 1)[0] if parts else ""
                    if command not in {"/start", "/help"}:
                        await event.answer(
                            "✨ Главное меню обновлено",
                            reply_markup=main_keyboard(),
                        )
                except Exception as error:
                    await self.db.release_menu_refresh(
                        event.chat.id, MAIN_KEYBOARD_VERSION
                    )
                    await self.reporter.report("Обновление главного меню", error)
        return await handler(event, data)


def subgroup_label(subgroup: int) -> str:
    return "Обе подгруппы" if subgroup == BOTH_SUBGROUPS else f"{subgroup}-я подгруппа"


def calendar_week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def week_label(start: date) -> str:
    end = start + timedelta(days=6)
    if start.year == end.year and start.month == end.month:
        return f"{start.day:02d}–{end.day:02d} {MONTHS[end.month]}"
    if start.year == end.year:
        return f"{start.day:02d} {MONTHS[start.month]} – {end.day:02d} {MONTHS[end.month]}"
    return (
        f"{start.day:02d} {MONTHS[start.month]} {start.year} – "
        f"{end.day:02d} {MONTHS[end.month]} {end.year}"
    )


def available_week_starts(
    schedules: dict[date, DaySchedule], today: date
) -> list[date]:
    current = calendar_week_start(today)
    future = {
        calendar_week_start(day)
        for day, schedule in schedules.items()
        if day >= current + timedelta(days=7) and schedule.lessons
    }
    return [current, *sorted(future)]


def build_router(
    db: Database,
    service: ScheduleService,
    reporter: ErrorReporter,
    donation_url: str,
) -> Router:
    router = Router()
    router.message.outer_middleware(MenuRefreshMiddleware(db, reporter))
    loading_search_schedules: set[str] = set()
    friends_locks: WeakValueDictionary[StorageKey, asyncio.Lock] = WeakValueDictionary()

    async def ask_group(message: Message, state: FSMContext, mode: str, *, replace: bool = False) -> None:
        groups = await db.known_groups()
        await state.set_state(ProfileSetup.waiting_for_group)
        await state.set_data({"mode": mode, "suggested_groups": groups})
        keyboard = group_keyboard(groups)
        keyboard.inline_keyboard.append([
            InlineKeyboardButton(text="📋 Все группы", callback_data="group:profile"),
        ])
        publish = message.edit_text if replace else message.answer
        await publish(
            f"🎓 <b>Выбери свою учебную группу</b>\n\n{GROUP_SEARCH_HINT}",
            reply_markup=keyboard,
        )

    async def require_user(message: Message):
        user = await db.get_user(message.chat.id)
        if not user:
            await message.answer("Сначала создай профиль командой /start 👇")
        return user

    def user_settings_keyboard(user) -> Any:
        return settings_keyboard(
            bool(user["next_lesson_notifications"]),
            bool(user["lesson_start_notifications"]),
            bool(user["daily_schedule_notifications"]),
            bool(user["show_shared_groups"]),
            bool(user["highlight_current"]),
            day_off_enabled=bool(user["day_off_notifications"]),
        )

    async def check_group(
        message: Message, raw_group: str, *, replace: bool = False,
    ) -> tuple[Message, str, bool] | None:
        group_name = normalize_group(raw_group)
        if not 2 <= len(group_name) <= 40:
            await message.answer("Название группы выглядит неверно. Попробуй ещё раз.")
            return None
        text = f"🔎 Проверяю группу <b>{html.escape(group_name)}</b>…"
        if replace:
            await message.edit_text(text)
            checking = message
        else:
            checking = await message.answer(text)
        try:
            exists = await service.group_exists(group_name)
        except Exception as error:
            await reporter.report(f"Проверка группы {group_name}", error)
            await checking.edit_text("Сайт расписания сейчас недоступен. Попробуй ещё раз чуть позже 🙌")
            return None
        if not exists:
            await checking.edit_text(
                f"Группа <b>{html.escape(group_name)}</b> не найдена на сайте ВГЛТУ.\n"
                "Проверь название и отправь его ещё раз."
            )
            return None

        has_subgroups = False
        try:
            has_subgroups = await service.has_upcoming_subgroups(group_name)
        except Exception as error:
            await reporter.report(f"Проверка подгрупп {group_name}", error)
        return checking, group_name, has_subgroups

    async def ask_group_confirmation(
        message: Message, state: FSMContext, group_name: str, *, replace: bool = False,
    ) -> None:
        token = uuid4().hex[:12]
        await state.update_data(group_candidate={"token": token, "name": group_name})
        await state.set_state(ProfileSetup.waiting_for_group_confirmation)
        publish = message.edit_text if replace else message.answer
        await publish(
            f"🎓 Это твоя группа?\n\n<b>{html.escape(group_name)}</b>\n\n"
            "Проверь полное название перед выбором подгруппы.",
            reply_markup=group_confirmation_keyboard(token),
        )

    @router.callback_query(ProfileSetup.waiting_for_group_confirmation, F.data.regexp(
        r"^group:confirm:[0-9a-f]{12}:(?:yes|no)$"
    ))
    async def confirm_profile_group(callback: CallbackQuery, state: FSMContext) -> None:
        token, action = callback.data.rsplit(":", 2)[1:]
        data = await state.get_data()
        candidate = data.get("group_candidate")
        if not candidate or candidate["token"] != token:
            await callback.answer("Этот выбор устарел. Подтверди группу в последнем сообщении.")
            return
        message = callback.message
        if action == "no":
            await callback.answer()
            await ask_group(message, state, data["mode"], replace=True)
            return
        await state.set_state(ProfileSetup.checking_group)
        await callback.answer()
        checked = await check_group(message, candidate["name"], replace=True)
        if await state.get_state() != ProfileSetup.checking_group.state:
            return
        if (await state.get_data()).get("group_candidate") != candidate:
            return
        if checked is None:
            await state.set_state(ProfileSetup.waiting_for_group)
            return
        checking, group_name, has_subgroups = checked
        await db.remember_group(group_name)
        if data.get("mode") == "settings" and not await db.get_user(message.chat.id):
            await state.update_data(mode="onboarding")
        await state.update_data(group_name=group_name)
        await state.set_state(ProfileSetup.waiting_for_subgroup)
        await checking.edit_text(
            f"Группа <b>{html.escape(group_name)}</b> найдена ✅\n\nТеперь выбери подгруппу:",
            reply_markup=subgroup_keyboard(has_subgroups),
        )

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext) -> None:
        await state.clear()
        user = await db.get_user(message.chat.id)
        if user:
            await db.set_menu_version(message.chat.id, MAIN_KEYBOARD_VERSION)
            await message.answer(
                f"С возвращением! Твой профиль: <b>{html.escape(user['group_name'])}</b>, "
                f"<b>{subgroup_label(user['subgroup'])}</b>.",
                reply_markup=main_keyboard(),
            )
            return
        name = html.escape(message.from_user.first_name) if message.from_user else "друг"
        await message.answer(
            f"Привет, <b>{name}</b>! 👋\n\n"
            "Я слежу за расписанием, сообщаю об изменениях и напоминаю о парах."
            "\n\n"
            "<i>Автор @Papaya121\n"
            "Если есть какие-либо пожелания, то напишите</i>"
        )
        await ask_group(message, state, "onboarding")

    @router.callback_query(ProfileSetup.waiting_for_group, F.data.startswith("group:use:"))
    async def use_suggested_group(callback: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        groups = data.get("suggested_groups", [])
        try:
            index = int(callback.data.rsplit(":", 1)[1])
            group_name = groups[index]
        except (ValueError, IndexError, TypeError):
            await callback.answer("Отправь название группы сообщением", show_alert=True)
            return
        await callback.answer()
        await ask_group_confirmation(callback.message, state, group_name, replace=True)

    @router.message(Command("friends"))
    @router.message(F.text.in_({FRIENDS_BUTTON, "Друзья"}))
    async def friends(message: Message, state: FSMContext) -> None:
        if message.chat.type != "private":
            await message.answer("Открой «Друзья» в личном чате с ботом.")
            return
        async with friends_locks.setdefault(state.key, asyncio.Lock()):
            if await require_user(message):
                current = await state.get_state()
                previous = (await state.get_data()).get("message_id")
                await show_friends_list(message.answer, state, message.chat.id)
                if current in FriendsMenu.__all_states_names__ and previous is not None:
                    await remove_friends_screen(message, previous)

    @router.message(Command("search"))
    @router.message(F.text.in_({SEARCH_BUTTON, "Поиск"}))
    async def search(message: Message, state: FSMContext) -> None:
        if await state.get_state() in SEARCH_AND_FRIENDS_STATES:
            await state.clear()
        await message.answer(SEARCH_MENU_TEXT, reply_markup=search_keyboard())

    @router.callback_query(F.data == "search:menu")
    async def back_to_search(callback: CallbackQuery, state: FSMContext) -> None:
        if await state.get_state() in SEARCH_AND_FRIENDS_STATES:
            await state.clear()
        await callback.answer()
        await callback.message.edit_text(SEARCH_MENU_TEXT, reply_markup=search_keyboard())

    def directory_page(
        entries: Sequence[DirectoryItem], requested_page: int,
    ) -> tuple[Sequence[DirectoryItem], int, int]:
        page_count = (len(entries) + SEARCH_RESULTS_PER_PAGE - 1) // SEARCH_RESULTS_PER_PAGE
        page = min(requested_page, max(0, page_count - 1))
        start = page * SEARCH_RESULTS_PER_PAGE
        return entries[start:start + SEARCH_RESULTS_PER_PAGE], page, page_count

    @router.callback_query(F.data.regexp(r"^search:teacher(?::page:[0-9]{1,6})?$"))
    async def browse_teachers(callback: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(TeacherSearch.waiting_for_name)
        await callback.answer()
        requested_page = int(callback.data.rsplit(":", 1)[1]) if ":page:" in callback.data else 0
        teachers, page, page_count = directory_page(
            await service.rank_teachers(await service.teacher_directory(), callback.message.chat.id),
            requested_page,
        )
        text = "👤 <b>Преподаватели</b>\n\n"
        if teachers:
            text += f"Выбери преподавателя. Страница {page + 1} из {page_count}."
        else:
            text += "В загруженном расписании пока нет преподавателей."
        await callback.message.edit_text(
            f"{text}\n\n{TEACHER_SEARCH_HINT}",
            reply_markup=teacher_directory_keyboard(teachers, page, page_count),
        )

    @router.callback_query(F.data.regexp(r"^search:teacher:table:(?:page:)?[0-9]{1,6}$"))
    async def preview_teacher_table(callback: CallbackQuery) -> None:
        if not TEACHER_TABLE_ENABLED:
            await callback.answer("Просмотр таблицы пока отключён.")
            return
        requested_page = int(callback.data.rsplit(":", 1)[1])
        teachers, page, page_count = directory_page(
            await service.rank_teachers(await service.teacher_directory(), callback.message.chat.id),
            requested_page,
        )
        if not teachers:
            await callback.answer("В загруженном расписании пока нет преподавателей.")
            return
        content = {"html": format_teacher_table(teachers, page, page_count)}
        navigation = teacher_directory_keyboard([], page, page_count, table=True) if page_count > 1 else None
        message = callback.message
        if ":page:" in callback.data:
            method = EditRichMessage(
                chat_id=message.chat.id, message_id=message.message_id, parse_mode=None,
                rich_message=content, reply_markup=navigation,
            )
        else:
            method = SendRichMessage(
                chat_id=message.chat.id, message_thread_id=message.message_thread_id,
                rich_message=content, reply_markup=navigation,
            )
        try:
            await callback.bot(method)
        except (TelegramBadRequest, TelegramNotFound) as error:
            if not is_message_not_modified(error):
                logger.info("Telegram rejected teacher table preview: %s", error)
                await callback.answer("Telegram не смог показать таблицу.", show_alert=True)
                return
        await callback.answer()

    async def select_search_entry(
        state: FSMContext, name: str, *, page: int = 0, teacher_id: str | None = None,
        subjects: tuple[str, ...] = (), results_id: str | None = None, kind: SearchKind = "teacher",
    ) -> str:
        selection_id = uuid4().hex[:12]
        await state.set_state(GroupSearch.waiting_for_name if kind == "group" else TeacherSearch.waiting_for_name)
        await state.update_data(data={f"{kind}_selection": {
            "id": selection_id, "name": name, "teacher_id": teacher_id,
            "page": page, "subjects": subjects, "results_id": results_id,
        }})
        return selection_id

    async def show_teacher_card(
        publish, state: FSMContext, teacher: TeacherEntry, page: int = 0,
        *, results_id: str | None = None,
    ) -> None:
        selection_id = await select_search_entry(
            state, teacher.name, page=page, teacher_id=teacher.id,
            subjects=teacher.subjects, results_id=results_id,
        )
        await publish(
            format_search_details(teacher.name, teacher.subjects),
            reply_markup=search_details_keyboard(page, selection_id, results_id=results_id),
        )

    @router.callback_query(F.data.regexp(r"^search:teacher:open:[0-9a-f]{24}:[0-9]{1,6}(?::table)?$"))
    @router.callback_query(F.data.regexp(r"^search:teacher:match:[0-9a-f]{12}:[0-9a-f]{24}:[0-9]{1,6}$"))
    async def open_teacher(callback: CallbackQuery, state: FSMContext) -> None:
        _, _, action, *parts = callback.data.split(":")
        results_id = parts.pop(0) if action == "match" else None
        teacher_id, page = parts[:2]
        if results_id:
            results = (await state.get_data()).get("teacher_results")
            if not results or results["id"] != results_id:
                await callback.answer("Этот поиск устарел. Введи фамилию ещё раз.", show_alert=True)
                return
        teacher = service.teacher_by_id(teacher_id)
        if teacher is None:
            await callback.answer("Преподавателя больше нет в расписании. Открой список заново.")
            return
        await db.add_personal_teacher_click(callback.message.chat.id, teacher_id)
        service.record_teacher_click(teacher_id)
        await callback.answer()
        publish = callback.message.answer if callback.data.endswith(":table") else callback.message.edit_text
        await show_teacher_card(publish, state, teacher, int(page), results_id=results_id)

    @router.callback_query(F.data.regexp(
        r"^search:(?:teacher|group):schedule:[0-9a-f]{12}:(?:today|tomorrow|week|[0-9]{4}-[0-9]{2}-[0-9]{2})$"
    ))
    async def show_search_schedule(callback: CallbackQuery, state: FSMContext) -> None:
        _, kind, _, selection_id, period = callback.data.split(":")
        selection = (await state.get_data()).get(f"{kind}_selection")
        if not selection or selection["id"] != selection_id:
            await callback.answer("Эта карточка устарела. Открой поиск заново.", show_alert=True)
            return
        if selection_id in loading_search_schedules:
            await callback.answer("Расписание уже загружается.")
            return
        loading_search_schedules.add(selection_id)
        try:
            await callback.answer()
            await send_search_schedule(callback.message, state, selection, period, kind)
        finally:
            loading_search_schedules.remove(selection_id)

    async def send_search_schedule(
        message: Message, state: FSMContext, selection: dict, period: str, kind: SearchKind,
    ) -> None:
        now = datetime.now(service.timezone)
        today = now.date()
        name = selection["name"]
        user = await db.get_user(message.chat.id)
        highlight_current = bool(user["highlight_current"]) if user else True
        highlight_for = (user["group_name"], user["subgroup"]) if user else None
        subgroup = BOTH_SUBGROUPS
        if kind == "group" and user and normalize_group(user["group_name"]) == name:
            subgroup = user["subgroup"]
        view = WeekView(
            name, highlight_current=highlight_current, subgroup=subgroup, include_single_group=True,
            empty_text=SEARCH_EMPTY_SCHEDULE_TEXT, highlight_for=highlight_for,
        )
        selection_id = selection["id"]
        try:
            if kind == "group":
                schedules = await service.group_search_schedules(name, today)
            else:
                schedules = await service.teacher_schedules(
                    name, today, cached_teacher_id=selection["teacher_id"],
                )
            if period == "week":
                sent_schedule = await show_weeks(
                    message, schedules, now, view, prefix=f"search:{kind}:schedule:{selection_id}",
                    replace_menu=True,
                )
                if not sent_schedule:
                    return
            elif period in ("today", "tomorrow"):
                day = today if period == "today" else today + timedelta(days=1)
                title = "Сегодня" if period == "today" else "Завтра"
                schedule = schedules.get(day, DaySchedule(day, ())).for_subgroup(subgroup)
                await message.answer(format_schedule(
                    schedule, f"{title} · {name}",
                    now=now, highlight_current=highlight_current,
                    show_subgroups=subgroup == BOTH_SUBGROUPS, include_single_group=True,
                    empty_text=SEARCH_EMPTY_SCHEDULE_TEXT, highlight_for=highlight_for,
                ))
            else:
                await show_selected_week(message, schedules, now, view, period)
        except ScheduleLookupBusy:
            await message.answer("Слишком много запросов к расписанию. Попробуй чуть позже.")
            return
        except Exception as error:
            await reporter.report("Показ расписания из поиска", error)
            await message.answer("Сайт расписания временно недоступен. Попробуй позже 🙌")
            return

        current = (await state.get_data()).get(f"{kind}_selection")
        if not current or current["id"] != selection_id:
            return
        new_id = uuid4().hex[:12]
        hidden_period = period if period in ("today", "tomorrow") else None
        await message.answer(
            format_search_details(name, tuple(selection.get("subjects", ())), kind=kind),
            reply_markup=search_details_keyboard(
                selection.get("page", 0), new_id, hidden_period=hidden_period,
                results_id=selection.get("results_id"), kind=kind,
            ),
        )
        await state.update_data(data={f"{kind}_selection": {**selection, "id": new_id}})
        try:
            await message.delete()
        except TelegramAPIError as error:
            logger.info("Не удалось удалить старую карточку расписания: %s", error)
            try:
                await message.edit_reply_markup(reply_markup=None)
            except TelegramAPIError as markup_error:
                logger.info("Не удалось убрать кнопки со старой карточки: %s", markup_error)

    async def show_group_results(
        publish, groups: Sequence[GroupEntry], requested_page: int,
        *, query: str = "", results_id: str | None = None, scope: str = "search:group",
    ) -> None:
        rows, page, page_count = directory_page(groups, requested_page)
        title = f"Группы по запросу «{html.escape(query)}»" if query else "Группы"
        text = f"🎓 <b>{title}</b>\n\n"
        if groups:
            text += f"Выбери группу. Страница {page + 1} из {page_count}."
        else:
            text += "В списке пока нет подходящих групп."
        await publish(
            f"{text}\n\n{GROUP_SEARCH_HINT}",
            reply_markup=group_directory_keyboard(
                rows, page, page_count, results_id=results_id, scope=scope,
            ),
        )

    @router.callback_query(F.data.regexp(r"^search:group(?::page:[0-9]{1,6})?$"))
    @router.callback_query(F.data.regexp(r"^search:group:matches:[0-9a-f]{12}:[0-9]{1,6}$"))
    @router.callback_query(ProfileSetup.waiting_for_group, F.data.regexp(
        r"^group:profile(?::page:[0-9]{1,6}|:matches:[0-9a-f]{12}:[0-9]{1,6})?$"
    ))
    async def browse_search_groups(callback: CallbackQuery, state: FSMContext) -> None:
        query = ""
        results_id = None
        parts = callback.data.split(":")
        for_profile = parts[0] == "group"
        scope = ":".join(parts[:2])
        requested_page = int(parts[-1]) if len(parts) > 2 else 0
        if len(parts) > 2 and parts[2] == "matches":
            results_id = parts[3]
            results = (await state.get_data()).get("profile_group_results" if for_profile else "group_results")
            if not results or results["id"] != results_id:
                await callback.answer("Этот поиск устарел. Введи название группы ещё раз.", show_alert=True)
                return
            query = results["query"]
        if not for_profile:
            await state.set_state(GroupSearch.waiting_for_name)
        await callback.answer()
        groups = service.find_groups(query) if query else service.group_directory()
        await show_group_results(
            callback.message.edit_text, groups, requested_page,
            query=query, results_id=results_id, scope=scope,
        )

    async def show_group_card(
        publish, state: FSMContext, name: str, page: int = 0, *, results_id: str | None = None,
    ) -> None:
        selection_id = await select_search_entry(state, name, page=page, results_id=results_id, kind="group")
        await publish(
            format_search_details(name, kind="group"),
            reply_markup=search_details_keyboard(page, selection_id, results_id=results_id, kind="group"),
        )

    @router.callback_query(F.data.regexp(r"^search:group:open:[0-9a-f]{24}:[0-9]{1,6}$"))
    @router.callback_query(F.data.regexp(r"^search:group:match:[0-9a-f]{12}:[0-9a-f]{24}:[0-9]{1,6}$"))
    @router.callback_query(ProfileSetup.waiting_for_group, F.data.regexp(
        r"^group:profile:(?:open|match:[0-9a-f]{12}):[0-9a-f]{24}:[0-9]{1,6}$"
    ))
    async def open_search_group(callback: CallbackQuery, state: FSMContext) -> None:
        source, _, action, *parts = callback.data.split(":")
        for_profile = source == "group"
        results_id = parts.pop(0) if action == "match" else None
        group_id, page = parts
        if results_id:
            results = (await state.get_data()).get("profile_group_results" if for_profile else "group_results")
            if not results or results["id"] != results_id:
                await callback.answer("Этот поиск устарел. Введи название группы ещё раз.", show_alert=True)
                return
        group = service.group_by_id(group_id)
        if not group:
            await callback.answer("Группы больше нет в списке. Открой поиск заново.")
            return
        await callback.answer()
        if for_profile:
            await ask_group_confirmation(callback.message, state, group.name, replace=True)
            return
        service.record_group_click(group.name)
        await show_group_card(callback.message.edit_text, state, group.name, int(page), results_id=results_id)

    @router.message(ProfileSetup.waiting_for_group, F.text, ~F.text.startswith("/"))
    async def receive_group(message: Message, state: FSMContext) -> None:
        query = normalize_group(message.text)
        key = group_search_key(query).replace("_", "")
        if len(query) > 40 or len(key) < 2 or not key.isalnum():
            await message.answer(GROUP_SEARCH_HINT)
            return
        matches = service.find_groups(query)
        if len(matches) == 1:
            await ask_group_confirmation(message, state, matches[0].name)
            return
        if matches:
            results_id = uuid4().hex[:12]
            await state.update_data(profile_group_results={"id": results_id, "query": query})
            await show_group_results(
                message.answer, matches, 0, query=query, results_id=results_id, scope="group:profile",
            )
            return
        if COMPLETE_GROUP_NAME.fullmatch(query):
            await ask_group_confirmation(message, state, query)
            return
        await message.answer(
            f"В списке нет групп по запросу <b>{html.escape(query)}</b>.\n\n"
            "Попробуй ввести полное название, например <code>ИС2-261-ОБ</code>."
        )

    @router.callback_query(
        ProfileSetup.waiting_for_subgroup,
        F.data.in_({f"subgroup:{subgroup}" for subgroup in SUBGROUP_CHOICES}),
    )
    async def choose_subgroup(callback: CallbackQuery, state: FSMContext) -> None:
        subgroup = int(callback.data.split(":", 1)[1])
        data = await state.get_data()
        current = await db.get_user(callback.message.chat.id)
        group_name = data.get("group_name")
        if not group_name:
            await callback.answer("Сначала выбери группу через /start", show_alert=True)
            return
        user = callback.from_user
        if data.get("mode") == "onboarding" and current is None:
            await state.update_data(
                group_name=group_name,
                subgroup=subgroup,
                first_name=user.first_name,
                username=user.username,
            )
            await state.set_state(ProfileSetup.waiting_for_notifications)
            await callback.answer()
            await callback.message.edit_text(
                f"Группа: <b>{html.escape(group_name)}</b> ✅\n"
                f"<b>{subgroup_label(subgroup)}</b> ✅\n\n"
                "🔔 Уведомлять о следующей паре в конце текущей?",
                reply_markup=notification_choice_keyboard(),
            )
            return
        if current is None:
            await callback.answer("Настройка устарела. Нажми /start", show_alert=True)
            await state.clear()
            return
        await db.upsert_user(
            callback.message.chat.id, group_name, subgroup, user.first_name, user.username
        )
        await state.clear()
        await db.set_menu_version(callback.message.chat.id, MAIN_KEYBOARD_VERSION)
        await callback.answer("Сохранено!")
        await callback.message.edit_text(
            f"Готово! <b>{html.escape(group_name)}</b>, <b>{subgroup_label(subgroup)}</b> ✅\n"
            "Если расписание поменяется, я сразу напишу."
        )
        await callback.message.answer("Что показать?", reply_markup=main_keyboard())

    @router.callback_query(F.data.startswith("subgroup:"))
    async def stale_subgroup_choice(callback: CallbackQuery) -> None:
        await callback.answer(
            "Сначала выбери группу через /start или настройки", show_alert=True
        )

    @router.callback_query(
        ProfileSetup.waiting_for_notifications,
        F.data.startswith("setup_notifications:"),
    )
    async def choose_initial_notifications(callback: CallbackQuery, state: FSMContext) -> None:
        enabled = callback.data.endswith(":1")
        data = await state.get_data()
        group_name = data.get("group_name")
        subgroup = data.get("subgroup")
        if not group_name or subgroup not in SUBGROUP_CHOICES:
            await callback.answer("Настройка устарела. Нажми /start", show_alert=True)
            await state.clear()
            return
        await db.upsert_user(
            callback.message.chat.id,
            group_name,
            subgroup,
            data.get("first_name"),
            data.get("username"),
        )
        await db.set_next_lesson_notifications(callback.message.chat.id, enabled)
        await db.set_menu_version(callback.message.chat.id, MAIN_KEYBOARD_VERSION)
        await state.clear()
        status = "включены ✅" if enabled else "выключены ❌"
        await callback.answer("Профиль сохранён!")
        await callback.message.edit_text(
            "🎉 <b>Настройка завершена!</b>\n\n"
            f"Группа: <b>{html.escape(group_name)}</b>\n"
            f"<b>{subgroup_label(subgroup)}</b>\n"
            f"Уведомления о следующей паре: <b>{status}</b>"
        )
        await callback.message.answer("Что показать?", reply_markup=main_keyboard())

    async def show_day(message: Message, offset: int, title: str) -> None:
        user = await require_user(message)
        if not user:
            return
        day = datetime.now(service.timezone).date() + timedelta(days=offset)
        try:
            schedule = await service.for_day(user["group_name"], day, user["subgroup"])
            if offset == 0:
                await service.send_today(message, schedule, user)
                return
            await message.answer(format_schedule(
                schedule, title, bool(user["show_shared_groups"]),
                now=datetime.now(service.timezone),
                highlight_current=bool(user["highlight_current"]),
                show_subgroups=user["subgroup"] == BOTH_SUBGROUPS,
            ))
        except Exception as error:
            await reporter.report("Показ расписания на день", error)
            await message.answer("Не получилось связаться с сайтом расписания. Попробуй чуть позже 🙌")

    @router.message(Command("today"))
    @router.message(F.text == "📚 Сегодня")
    async def today(message: Message) -> None:
        await show_day(message, 0, "Сегодня")

    @router.message(Command("tomorrow"))
    @router.message(F.text == "🌙 Завтра")
    async def tomorrow(message: Message) -> None:
        await show_day(message, 1, "Завтра")

    @router.message(Command("week"))
    @router.message(F.text == "🗓 Неделя")
    async def week(message: Message) -> None:
        user = await require_user(message)
        if not user:
            return
        try:
            schedules = await service.schedules(user["group_name"])
            await show_weeks(
                message, schedules, datetime.now(service.timezone), WeekView.for_profile(user),
            )
        except Exception as error:
            await reporter.report("Показ расписания на неделю", error)
            await message.answer("Сайт расписания временно недоступен. Попробуй позже 🙌")

    async def show_weeks(
        message: Message, schedules: dict[date, DaySchedule], now: datetime, view: WeekView,
        *, prefix: str = "week", replace_menu: bool = False,
    ) -> bool:
        today = now.date()
        weeks = available_week_starts(schedules, today)
        if len(weeks) > 1:
            send_picker = message.edit_text if replace_menu else message.answer
            await send_picker(
                f"🗓 Сегодня {today.day} {MONTHS[today.month]}. "
                "<b>Какую неделю показать?</b>",
                reply_markup=week_keyboard(weeks, [week_label(start) for start in weeks], prefix=prefix),
            )
            return False
        await send_week(message, schedules, weeks[0], now, view)
        return True

    async def send_week(
        message: Message, schedules: dict[date, DaySchedule], start: date, now: datetime,
        view: WeekView,
    ) -> None:
        await message.answer(
            f"🗓 <b>{week_label(start)} · {html.escape(view.title)}</b>"
        )
        for offset in range(7):
            day = start + timedelta(days=offset)
            schedule = schedules.get(day)
            if schedule is None:
                text = f"<b>{human_date(day)}</b>\nРасписание ещё не опубликовано."
                if view.highlight_current and day == now.date():
                    text = f"<b>{human_date(day)}\nРасписание ещё не опубликовано.</b>"
                await message.answer(text)
            else:
                await message.answer(
                    format_schedule(
                        schedule.for_subgroup(view.subgroup),
                        show_shared_groups=view.show_shared_groups,
                        now=now, highlight_current=view.highlight_current,
                        weekly=True,
                        show_subgroups=view.subgroup == BOTH_SUBGROUPS,
                        include_single_group=view.include_single_group,
                        empty_text=view.empty_text,
                        highlight_for=view.highlight_for,
                        schedule_group=view.schedule_group,
                    )
                )

    async def show_selected_week(
        message: Message, schedules: dict[date, DaySchedule], now: datetime, view: WeekView,
        start_value: str,
    ) -> None:
        try:
            start = date.fromisoformat(start_value)
        except ValueError:
            start = None
        if start is None or start not in available_week_starts(schedules, now.date()):
            await message.answer("Выбор недели устарел. Нажми «🗓 Неделя» ещё раз.")
            return
        await send_week(message, schedules, start, now, view)

    def friends_keyboard(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=action) for label, action in row]
            for row in rows
        ])

    async def show_friends_screen(
        publish, state: FSMContext, text: str, keyboard: InlineKeyboardMarkup,
        *, step: str = "browse", **data,
    ) -> None:
        previous_state = await state.get_state()
        token = uuid4().hex[:12]
        for row in keyboard.inline_keyboard:
            for button in row:
                button.callback_data = f"friends:{token}:{button.callback_data}"
        shown = await publish(text, reply_markup=keyboard)
        if await state.get_state() != previous_state:
            return
        await state.set_data({
            "token": token, "message_id": shown.message_id, "step": step, **data,
        })
        await state.set_state(
            FriendsMenu.waiting_for_text if step in ("name", "group") else FriendsMenu.browsing
        )

    async def show_friends_list(publish, state: FSMContext, owner_id: int, page: int = 0) -> None:
        entries = await db.list_friends(owner_id)
        page_count = (len(entries) + FRIENDS_PER_PAGE - 1) // FRIENDS_PER_PAGE
        page = min(page, max(0, page_count - 1))
        start = page * FRIENDS_PER_PAGE
        rows = [[(friend["name"], f"open:{friend['id']}")]
                for friend in entries[start:start + FRIENDS_PER_PAGE]]
        navigation = [
            (label, f"list:{target}")
            for label, target in (("⬅️ Назад", page - 1), ("Дальше ➡️", page + 1))
            if 0 <= target < page_count
        ]
        if navigation:
            rows.append(navigation)
        rows.append([("➕ Добавить друга", "add")])
        hint = "Выбери друга, чтобы посмотреть расписание." if entries else "Список друзей пока пуст."
        text = f"👥 <b>Друзья</b>\n\n{hint}"
        await show_friends_screen(publish, state, text, friends_keyboard(*rows), page=page)

    async def show_friend_card(
        publish, state: FSMContext, friend, page: int, *, hidden_period: str | None = None,
    ) -> None:
        await show_friends_screen(
            publish, state,
            f"👤 <b>{html.escape(friend['name'])}</b>\n"
            f"🎓 {html.escape(friend['group_name'])} · {subgroup_label(friend['subgroup'])}",
            friends_keyboard(
                [(label, f"schedule:{period}") for label, period in (
                    ("📚 Сегодня", "today"), ("🌙 Завтра", "tomorrow"), ("🗓 Неделя", "week"),
                ) if period != hidden_period],
                [("✏️ Редактировать", "edit")],
                [("⬅️ К друзьям", "list")],
            ),
            friend_id=friend["id"], page=page,
        )

    async def ask_friend_group(
        publish, state: FSMContext, data: dict, *, name: str | None = None,
    ) -> None:
        groups = await db.known_groups()
        friend_id = data.get("friend_id")
        keyboard = group_keyboard(groups, prefix="pick")
        keyboard.inline_keyboard.extend(friends_keyboard([
            ("⬅️ Назад", "edit" if friend_id is not None else "add"),
        ]).inline_keyboard)
        await show_friends_screen(
            publish, state,
            "🎓 <b>Выбери учебную группу друга</b>\n\n"
            "Нажми кнопку или отправь название сообщением.\n"
            "Например: <code>ИМ2-262-ОБ</code>",
            keyboard, step="group", page=data["page"], friend_id=friend_id,
            name=name, groups=groups,
        )

    async def friend_screen_is_current(state: FSMContext, token: str) -> bool:
        return (
            await state.get_state() in FriendsMenu.__all_states_names__
            and (await state.get_data()).get("token") == token
        )

    async def remove_friends_screen(message: Message, message_id: int) -> None:
        try:
            await message.bot.delete_message(chat_id=message.chat.id, message_id=message_id)
        except TelegramAPIError:
            try:
                await message.bot.edit_message_reply_markup(
                    chat_id=message.chat.id, message_id=message_id, reply_markup=None,
                )
            except TelegramAPIError as error:
                logger.info("Не удалось убрать старое меню друзей: %s", error)

    async def accept_friend_group(
        message: Message, state: FSMContext, data: dict, raw_group: str,
    ) -> None:
        checked = await check_group(message, raw_group)
        if checked is None or not await friend_screen_is_current(state, data["token"]):
            return
        checking, group_name, has_subgroups = checked
        keyboard = subgroup_keyboard(has_subgroups)
        keyboard.inline_keyboard.extend(
            friends_keyboard([("⬅️ К выбору группы", "group")]).inline_keyboard,
        )
        await show_friends_screen(
            checking.edit_text, state,
            f"Группа <b>{html.escape(group_name)}</b> найдена ✅\n\nТеперь выбери подгруппу:",
            keyboard, step="subgroup", page=data["page"], friend_id=data.get("friend_id"),
            name=data.get("name"), group_name=group_name,
        )
        await remove_friends_screen(message, data["message_id"])

    async def send_friend_schedule(
        message: Message, state: FSMContext, friend, data: dict, period: str,
    ) -> None:
        now = datetime.now(service.timezone)
        user = await db.get_user(message.chat.id)
        title = f"{friend['name']} · {friend['group_name']}"
        subgroup = friend["subgroup"]
        view = WeekView(
            title, highlight_current=False,
            show_shared_groups=user is None or bool(user["show_shared_groups"]), subgroup=subgroup,
            highlight_for=(user["group_name"], user["subgroup"]) if user else None,
            schedule_group=friend["group_name"],
        )
        try:
            if period in ("today", "tomorrow"):
                day = now.date() if period == "today" else now.date() + timedelta(days=1)
                day_title = "Сегодня" if period == "today" else "Завтра"
                schedule = await service.for_day(friend["group_name"], day, subgroup)
                if not await friend_screen_is_current(state, data["token"]):
                    return
                await message.answer(format_schedule(
                    schedule, f"{day_title} · {title}", view.show_shared_groups,
                    now=now, highlight_current=view.highlight_current,
                    show_subgroups=subgroup == BOTH_SUBGROUPS,
                    highlight_for=view.highlight_for,
                    schedule_group=view.schedule_group,
                ))
            else:
                schedules = await service.schedules(friend["group_name"])
                if not await friend_screen_is_current(state, data["token"]):
                    return
                if period == "week":
                    weeks = available_week_starts(schedules, now.date())
                    if len(weeks) > 1:
                        keyboard = week_keyboard(
                            weeks, [week_label(start) for start in weeks], prefix="schedule",
                        )
                        keyboard.inline_keyboard.extend(
                            friends_keyboard([("⬅️ К другу", "card")]).inline_keyboard,
                        )
                        await show_friends_screen(
                            message.edit_text, state, "🗓 <b>Какую неделю показать?</b>", keyboard,
                            friend_id=friend["id"], page=data["page"],
                        )
                        return
                    await send_week(message, schedules, weeks[0], now, view)
                else:
                    await show_selected_week(message, schedules, now, view, period)
        except Exception as error:
            await reporter.report("Показ расписания друга", error)
            await message.answer("Сайт расписания временно недоступен. Попробуй позже 🙌")
            return

        if await friend_screen_is_current(state, data["token"]):
            await show_friend_card(
                message.answer, state, friend, data["page"], hidden_period=period,
            )
            await remove_friends_screen(message, message.message_id)

    @router.callback_query(F.data.regexp(
        r"^friends:[0-9a-f]{12}:(?:list(?::[0-9]{1,6})?|open:[0-9]{1,18}|"
        r"add|card|edit|rename|group|delete|confirm|pick:[0-9]{1,6}|subgroup:[012]|"
        r"schedule:(?:today|tomorrow|week|[0-9]{4}-[0-9]{2}-[0-9]{2}))$"
    ))
    async def friends_action(callback: CallbackQuery, state: FSMContext) -> None:
        message = callback.message
        if not isinstance(message, Message) or message.chat.type != "private":
            await callback.answer("Открой «Друзья» заново в личном чате с ботом.")
            return
        lock = friends_locks.setdefault(state.key, asyncio.Lock())
        if lock.locked():
            await callback.answer("Подожди, предыдущий запрос ещё обрабатывается.")
            return
        async with lock:
            _, token, action, *args = callback.data.split(":")
            data = await state.get_data()
            if (
                data.get("message_id") != message.message_id
                or not await friend_screen_is_current(state, token)
            ):
                await callback.answer("Это меню устарело. Открой «Друзья» заново.")
                return
            choosing_subgroup = action == "subgroup" and data["step"] == "subgroup"
            if not choosing_subgroup:
                await callback.answer()
            owner_id = message.chat.id
            page = data["page"]
            publish = message.edit_text
            if action == "list":
                await show_friends_list(publish, state, owner_id, int(args[0]) if args else page)
                return
            if action == "add":
                await show_friends_screen(
                    publish, state, "Как зовут друга? Отправь имя сообщением.",
                    friends_keyboard([("⬅️ К друзьям", "list")]), step="name", page=page,
                )
                return

            friend_id = int(args[0]) if action == "open" else data.get("friend_id")
            friend = None
            if friend_id is not None:
                friend = await db.get_friend(owner_id, friend_id)
                if friend is None:
                    if choosing_subgroup:
                        await callback.answer("Друга больше нет в списке.")
                    await show_friends_list(publish, state, owner_id, page)
                    return

            if action == "group" and (friend_id is not None or data.get("name")):
                await ask_friend_group(publish, state, data, name=data.get("name"))
            elif action == "pick" and data["step"] == "group":
                index = int(args[0])
                if index < len(data["groups"]):
                    await accept_friend_group(message, state, data, data["groups"][index])
            elif choosing_subgroup:
                subgroup = int(args[0])
                if friend_id is None:
                    try:
                        friend_id = await db.add_friend(
                            owner_id, data["name"], data["group_name"], subgroup,
                        )
                    except DuplicateFriendNameError:
                        await callback.answer()
                        await show_friends_screen(
                            publish, state, DUPLICATE_FRIEND_NAME_TEXT,
                            friends_keyboard([("⬅️ К друзьям", "list")]), step="name", page=page,
                        )
                        return
                    saved = friend_id is not None
                    if saved:
                        await state.update_data(friend_id=friend_id)
                else:
                    saved = await db.change_friend_group(owner_id, friend_id, data["group_name"], subgroup)
                if not saved:
                    await callback.answer(
                        "Эта группа и подгруппа уже выбраны в твоём профиле. Выбери другой вариант.",
                        show_alert=True,
                    )
                    return
                await callback.answer()
                friend = await db.get_friend(owner_id, friend_id)
                await show_friend_card(publish, state, friend, page)
            elif friend is not None:
                if action in ("open", "card"):
                    await show_friend_card(publish, state, friend, page)
                elif action == "schedule":
                    await send_friend_schedule(message, state, friend, data, args[0])
                elif action == "edit":
                    await show_friends_screen(
                        publish, state, f"✏️ <b>{html.escape(friend['name'])}</b>",
                        friends_keyboard(
                            [("🎓 Сменить группу", "group")],
                            [("✏️ Переименовать", "rename")],
                            [("🗑 Удалить", "delete")],
                            [("⬅️ К другу", "card")],
                        ),
                        friend_id=friend_id, page=page,
                    )
                elif action == "rename":
                    await show_friends_screen(
                        publish, state, "Отправь новое имя друга сообщением.",
                        friends_keyboard([("⬅️ Назад", "edit")]),
                        step="name", friend_id=friend_id, page=page,
                    )
                elif action == "delete":
                    await show_friends_screen(
                        publish, state, f"Удалить <b>{html.escape(friend['name'])}</b> из списка друзей?",
                        friends_keyboard([("🗑 Удалить", "confirm"), ("Отмена", "edit")]),
                        step="delete", friend_id=friend_id, page=page,
                    )
                elif action == "confirm" and data["step"] == "delete":
                    await db.delete_friend(owner_id, friend_id)
                    await show_friends_list(publish, state, owner_id, page)

    @router.callback_query(F.data.startswith("week:"))
    async def choose_week(callback: CallbackQuery) -> None:
        await callback.answer()
        user = await db.get_user(callback.message.chat.id)
        if not user:
            await callback.message.answer("Сначала создай профиль командой /start 👇")
            return
        try:
            schedules = await service.schedules(user["group_name"])
            await show_selected_week(
                callback.message, schedules, datetime.now(service.timezone), WeekView.for_profile(user),
                callback.data.split(":", 1)[1],
            )
        except Exception as error:
            await reporter.report("Показ выбранной недели", error)
            await callback.message.answer("Сайт расписания временно недоступен. Попробуй позже 🙌")

    @router.message(Command("settings"))
    @router.message(F.text == "⚙️ Настройки")
    async def settings(message: Message, state: FSMContext) -> None:
        await state.clear()
        user = await db.get_user_settings(message.chat.id)
        if not user:
            await ask_group(message, state, "onboarding")
            return
        await message.answer(
            f"Группа: <b>{html.escape(user['group_name'])}</b>\n"
            f"<b>{subgroup_label(user['subgroup'])}</b>\n"
            f"Пользователи: <b>{user['user_count']}</b> (вы {user['user_number']})\n\n"
            "Здесь можно изменить профиль, отображение расписания и уведомления:",
            reply_markup=user_settings_keyboard(user),
        )

    @router.callback_query(F.data == "settings:group")
    async def change_group(callback: CallbackQuery, state: FSMContext) -> None:
        await callback.answer()
        await ask_group(callback.message, state, "settings")

    @router.callback_query(F.data == "notifications:toggle")
    async def toggle_notifications(callback: CallbackQuery) -> None:
        user = await db.get_user(callback.message.chat.id)
        if not user:
            await callback.answer("Сначала создай профиль через /start", show_alert=True)
            return
        enabled = await db.toggle_next_lesson_notifications(callback.message.chat.id)
        status = "включены ✅" if enabled else "выключены ❌"
        await callback.answer(f"Уведомления {status}")
        await callback.message.edit_reply_markup(
            reply_markup=user_settings_keyboard(await db.get_user(callback.message.chat.id))
        )

    @router.callback_query(F.data == "notifications:start:toggle")
    async def toggle_start_notifications(callback: CallbackQuery) -> None:
        user = await db.get_user(callback.message.chat.id)
        if not user:
            await callback.answer("Сначала создай профиль через /start", show_alert=True)
            return
        enabled = await db.toggle_lesson_start_notifications(callback.message.chat.id)
        status = "включены ✅" if enabled else "выключены ❌"
        await callback.answer(f"Уведомления о начале пары {status}")
        await callback.message.edit_reply_markup(
            reply_markup=user_settings_keyboard(await db.get_user(callback.message.chat.id))
        )

    @router.callback_query(F.data == "notifications:daily:toggle")
    async def toggle_daily_notifications(callback: CallbackQuery) -> None:
        user = await db.get_user(callback.message.chat.id)
        if not user:
            await callback.answer("Сначала создай профиль через /start", show_alert=True)
            return
        enabled = await db.toggle_daily_schedule_notifications(callback.message.chat.id)
        status = "включена ✅" if enabled else "выключена ❌"
        await callback.answer(f"Рассылка утром и в конце дня {status}")
        await callback.message.edit_reply_markup(
            reply_markup=user_settings_keyboard(await db.get_user(callback.message.chat.id))
        )

    @router.callback_query(F.data == "notifications:day_off:toggle")
    async def toggle_day_off_notifications(callback: CallbackQuery) -> None:
        user = await db.get_user(callback.message.chat.id)
        if not user:
            await callback.answer("Сначала создай профиль через /start", show_alert=True)
            return
        enabled = await db.toggle_day_off_notifications(callback.message.chat.id)
        status = "включено ✅" if enabled else "выключено ❌"
        await callback.answer(f"Сообщение утром, если пар нет, {status}")
        await callback.message.edit_reply_markup(
            reply_markup=user_settings_keyboard(await db.get_user(callback.message.chat.id))
        )

    @router.callback_query(F.data == "settings:groups:toggle")
    async def toggle_shared_groups(callback: CallbackQuery) -> None:
        user = await db.get_user(callback.message.chat.id)
        if not user:
            await callback.answer("Сначала создай профиль через /start", show_alert=True)
            return
        enabled = await db.toggle_show_shared_groups(callback.message.chat.id)
        await callback.answer(
            "Группы на общих парах показываются" if enabled
            else "Группы на общих парах скрыты"
        )
        await callback.message.edit_reply_markup(
            reply_markup=user_settings_keyboard(await db.get_user(callback.message.chat.id))
        )

    @router.callback_query(F.data == "settings:highlight:toggle")
    async def toggle_highlight(callback: CallbackQuery) -> None:
        user = await db.get_user(callback.message.chat.id)
        if not user:
            await callback.answer("Сначала создай профиль через /start", show_alert=True)
            return
        enabled = await db.toggle_highlight_current(callback.message.chat.id)
        await service.refresh_today_messages(callback.message.chat.id)
        await callback.answer(
            "Выделение включено ✅" if enabled else "Выделение выключено ❌"
        )
        await callback.message.edit_reply_markup(
            reply_markup=user_settings_keyboard(await db.get_user(callback.message.chat.id))
        )

    @router.message(Command("donate"))
    @router.message(F.text == "❤️ Поддержать разработчика")
    async def donate(message: Message) -> None:
        await message.answer(
            "❤️ <b>Поддержать разработчика</b>\n\n"
            "Бот полностью бесплатный, я разрабатываю и поддерживаю его "
            "в свободное время.\n\n"
            "Если бот оказался полезен и хочется сказать спасибо, можешь "
            "поддержать его развитие любой суммой :)"
            "\n\n<b>Банк: </b> Т-Банк"
            "\n<b>Телефон: </b> +7 (908) 604-70-55"
            "\n<b>Получатель: </b> Владимир Ч.",
            reply_markup=donation_keyboard(donation_url),
        )

    @router.message(Command("help"))
    async def help_command(message: Message) -> None:
        await message.answer(
            "<b>Что я умею</b>\n\n"
            "📚 /today — расписание на сегодня\n"
            "🌙 /tomorrow — на завтра\n"
            "🗓 /week — на неделю\n"
            "⚙️ /settings — группа, подгруппа и уведомления\n\n"
            "👥 /friends — расписание друзей\n"
            "🔍 /search — меню поиска расписания\n\n"
            "❤️ /donate — поддержать разработчика\n\n"
            "Изменения проверяются автоматически каждые 20 минут.",
            reply_markup=main_keyboard(),
        )

    @router.message(FriendsMenu.waiting_for_text, F.text, ~F.text.startswith("/"))
    async def friends_text(message: Message, state: FSMContext) -> None:
        lock = friends_locks.setdefault(state.key, asyncio.Lock())
        if lock.locked():
            await message.answer("Подожди, предыдущий запрос ещё обрабатывается.")
            return
        async with lock:
            if await state.get_state() != FriendsMenu.waiting_for_text.state:
                return
            data = await state.get_data()
            if data["step"] == "group":
                await accept_friend_group(message, state, data, message.text)
                return
            name = " ".join(message.text.split())
            if not 1 <= len(name) <= 64:
                await message.answer("Введи имя длиной от 1 до 64 символов.")
                return
            owner_id = message.chat.id
            friend_id = data.get("friend_id")
            if friend_id is None:
                if await db.friend_name_taken(owner_id, name):
                    await message.answer(DUPLICATE_FRIEND_NAME_TEXT)
                    return
                await ask_friend_group(message.answer, state, data, name=name)
            else:
                try:
                    await db.rename_friend(owner_id, friend_id, name)
                except DuplicateFriendNameError:
                    await message.answer(DUPLICATE_FRIEND_NAME_TEXT)
                    return
                friend = await db.get_friend(owner_id, friend_id)
                if friend is None:
                    await show_friends_list(message.answer, state, owner_id, data["page"])
                else:
                    await show_friend_card(message.answer, state, friend, data["page"])
            await remove_friends_screen(message, data["message_id"])

    @router.message(TeacherSearch.waiting_for_name, F.text, ~F.text.startswith("/"))
    async def search_teacher_by_name(message: Message, state: FSMContext) -> None:
        query = message.text.strip()
        if (
            len(query) > 100 or len(teacher_search_key(query)) < 2
            or any(not char.isalpha() and char not in " .-'’" for char in query)
        ):
            await message.answer(TEACHER_SEARCH_HINT)
            return
        matches = service.find_teachers(query)
        if len(matches) == 1:
            await show_teacher_card(message.answer, state, matches[0])
            return
        if matches:
            results_id = uuid4().hex[:12]
            await state.update_data(teacher_results={"id": results_id, "query": query})
            await show_teacher_matches(
                message.answer, await service.rank_teachers(matches, message.chat.id), query, results_id, 0,
            )
            return

        names = teacher_name_variants(query)
        if not names:
            await message.answer(
                f"В загруженных расписаниях не нашлось преподавателя по запросу "
                f"<b>{html.escape(query)}</b>.\n\n{TEACHER_SEARCH_HINT}"
            )
            return
        result = await message.answer("🔎 Ищу расписание на сайте ВГЛТУ…")
        try:
            today = datetime.now(service.timezone).date()
            for name in names:
                schedules = await service.teacher_schedules(name, today)
                if any(schedule.lessons for schedule in schedules.values()):
                    break
            else:
                await result.edit_text(
                    f"На сайте не нашлось пар для <b>{html.escape(names[0])}</b>.\n\n"
                    f"{TEACHER_SEARCH_HINT}",
                    reply_markup=search_details_keyboard(0),
                )
                return
        except ScheduleLookupBusy:
            await result.edit_text("Слишком много запросов к расписанию. Попробуй чуть позже.")
            return
        except Exception as error:
            await reporter.report("Поиск расписания преподавателя на сайте ВГЛТУ", error)
            await result.edit_text("Сайт расписания сейчас недоступен. Попробуй чуть позже.")
            return
        selection_id = await select_search_entry(state, name)
        await result.edit_text(
            format_search_details(name), reply_markup=search_details_keyboard(0, selection_id),
        )

    @router.message(GroupSearch.waiting_for_name, F.text, ~F.text.startswith("/"))
    async def search_group_by_name(message: Message, state: FSMContext) -> None:
        query = normalize_group(message.text)
        key = group_search_key(query)
        if len(query) > 40 or len(key) < 2 or not key.isalnum():
            await message.answer(GROUP_SEARCH_HINT)
            return
        matches = service.find_groups(query)
        if len(matches) == 1:
            await show_group_card(message.answer, state, matches[0].name)
            return
        if matches:
            results_id = uuid4().hex[:12]
            await state.update_data(group_results={"id": results_id, "query": query})
            await show_group_results(message.answer, matches, 0, query=query, results_id=results_id)
            return
        if not GROUP_RE.fullmatch(query):
            await message.answer(
                f"В списке нет групп по запросу <b>{html.escape(query)}</b>.\n\n"
                "Попробуй ввести полное название, например <code>ИС2-261-ОБ</code>."
            )
            return
        result = await message.answer("🔎 Ищу расписание на сайте ВГЛТУ…")
        try:
            schedules = await service.group_search_schedules(query, datetime.now(service.timezone).date())
        except ScheduleLookupBusy:
            await result.edit_text("Слишком много запросов к расписанию. Попробуй чуть позже.")
            return
        except Exception as error:
            await reporter.report("Поиск расписания группы на сайте ВГЛТУ", error)
            await result.edit_text("Сайт расписания сейчас недоступен. Попробуй чуть позже.")
            return
        if not any(schedule.lessons for schedule in schedules.values()):
            await result.edit_text(f"На сайте не нашлось пар для группы <b>{html.escape(query)}</b>.")
            return
        await db.remember_group(query)
        await show_group_card(result.edit_text, state, query)

    async def show_teacher_matches(
        publish, matches: Sequence[TeacherEntry], query: str, results_id: str, requested_page: int,
    ) -> None:
        teachers, page, page_count = directory_page(matches, requested_page)
        text = f"👤 <b>Преподаватели по запросу «{html.escape(query)}»</b>\n\n"
        if teachers:
            text += f"Выбери преподавателя. Страница {page + 1} из {page_count}."
        else:
            text += "В загруженных расписаниях больше нет совпадений."
        await publish(
            text, reply_markup=teacher_directory_keyboard(
                teachers, page, page_count, results_id=results_id,
            ),
        )

    @router.callback_query(F.data.regexp(r"^search:teacher:matches:[0-9a-f]{12}:[0-9]{1,6}$"))
    async def browse_teacher_matches(callback: CallbackQuery, state: FSMContext) -> None:
        results_id, page = callback.data.rsplit(":", 2)[1:]
        results = (await state.get_data()).get("teacher_results")
        if not results or results["id"] != results_id:
            await callback.answer("Этот поиск устарел. Введи фамилию ещё раз.", show_alert=True)
            return
        await callback.answer()
        await show_teacher_matches(
            callback.message.edit_text, await service.rank_teachers(
                service.find_teachers(results["query"]), callback.message.chat.id,
            ),
            results["query"], results_id, int(page),
        )

    @router.error()
    async def unhandled_error(event: ErrorEvent) -> bool:
        if is_message_not_modified(event.exception):
            return True
        await reporter.report("Необработанная ошибка Telegram-обработчика", event.exception)
        return True

    return router
