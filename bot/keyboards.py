from collections.abc import Sequence
from datetime import date

from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup

from bot.group_directory import GroupEntry
from bot.models import BOTH_SUBGROUPS
from bot.teacher_directory import TeacherEntry


MAIN_KEYBOARD_VERSION = 5
FRIENDS_BUTTON = "👥 Друзья"
SEARCH_BUTTON = "🔍 Поиск"
SEARCH_RESULTS_PER_PAGE = 6
TEACHER_TABLE_ENABLED = False


def subgroup_keyboard(has_subgroups: bool = False) -> InlineKeyboardMarkup:
    both_label = "Показывать обе 👎" if has_subgroups else "Показывать обе"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="1️⃣ Первая", callback_data="subgroup:1"),
            InlineKeyboardButton(text="2️⃣ Вторая", callback_data="subgroup:2"),
        ],
        [InlineKeyboardButton(
            text=both_label, callback_data=f"subgroup:{BOTH_SUBGROUPS}",
        )],
    ])


def group_keyboard(groups: list[str], *, prefix: str = "group:use") -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(text=f"🎓 {group_name}", callback_data=f"{prefix}:{index}")
        for index, group_name in enumerate(groups)
    ]
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def group_confirmation_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Да, это моя группа", callback_data=f"group:confirm:{token}:yes")],
        [InlineKeyboardButton(text="✏️ Нет, выбрать другую", callback_data=f"group:confirm:{token}:no")],
    ])


def notification_choice_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Да, уведомлять", callback_data="setup_notifications:1"),
        InlineKeyboardButton(text="❌ Нет", callback_data="setup_notifications:0"),
    ]])


def week_keyboard(
    weeks: list[date], labels: list[str], *, prefix: str = "week",
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"{prefix}:{week.isoformat()}")]
        for week, label in zip(weeks, labels, strict=True)
    ])


def settings_keyboard(
    next_lesson_enabled: bool, lesson_start_enabled: bool,
    daily_schedule_enabled: bool, show_shared_groups: bool,
    highlight_current: bool = True, *, day_off_enabled: bool = True,
) -> InlineKeyboardMarkup:
    next_status = "✅ Включены" if next_lesson_enabled else "❌ Выключены"
    start_status = "✅ Включены" if lesson_start_enabled else "❌ Выключены"
    daily_status = "✅ Включена" if daily_schedule_enabled else "❌ Выключена"
    day_off_status = "✅ Включено" if day_off_enabled else "❌ Выключено"
    groups_status = "✅ Включено" if show_shared_groups else "❌ Выключено"
    highlight_status = "✅ Включено" if highlight_current else "❌ Выключено"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"Следующая пара: {next_status}",
            callback_data="notifications:toggle",
        )],
        [InlineKeyboardButton(
            text=f"Начало пары: {start_status}",
            callback_data="notifications:start:toggle",
        )],
        [InlineKeyboardButton(
            text=f"Утро и конец дня: {daily_status}",
            callback_data="notifications:daily:toggle",
        )],
        [InlineKeyboardButton(
            text=f"Утром, если пар нет: {day_off_status}",
            callback_data="notifications:day_off:toggle",
        )],
        [InlineKeyboardButton(
            text=f"Группы на общих парах: {groups_status}",
            callback_data="settings:groups:toggle",
        )],
        [InlineKeyboardButton(
            text=f"Выделение текущей пары / дня: {highlight_status}",
            callback_data="settings:highlight:toggle",
        )],
        [InlineKeyboardButton(text="🎓 Сменить группу", callback_data="settings:group")],
    ])


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Обновить статистику", callback_data="admin:stats")],
        [InlineKeyboardButton(text="📣 Создать рассылку", callback_data="admin:broadcast")],
        [InlineKeyboardButton(text="📥 Скачать пользователей", callback_data="admin:users_export")],
        [InlineKeyboardButton(text="🛑 Отключения", callback_data="admin:controls")],
    ])


def admin_controls_keyboard(maintenance: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="🟢 Вернуть обычный режим" if maintenance else "⏸ Приостановить для пользователей",
            callback_data="admin:maintenance:off" if maintenance else "admin:maintenance:request",
        )],
        [InlineKeyboardButton(text="🔴 Полностью отключить бота", callback_data="admin:shutdown:request")],
        [InlineKeyboardButton(text="↩️ В админку", callback_data="admin:stats")],
    ])


def admin_confirm_keyboard(confirm: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Да, продолжить", callback_data=confirm)],
        [InlineKeyboardButton(text="Нет, отменить", callback_data="admin:controls")],
    ])


def broadcast_confirmation_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Отправить всем", callback_data="admin:broadcast_confirm"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="admin:broadcast_cancel"),
    ]])


def broadcast_audience_keyboard(groups: list[str]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(
        text="👥 Всем пользователям", callback_data="admin:audience:all"
    )]]
    group_buttons = [
        InlineKeyboardButton(text=f"🎓 {name}", callback_data=f"admin:audience:{index}")
        for index, name in enumerate(groups)
    ]
    rows.extend(
        group_buttons[index:index + 2]
        for index in range(0, len(group_buttons), 2)
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📚 Сегодня"), KeyboardButton(text="🌙 Завтра")],
            [KeyboardButton(text="🗓 Неделя"), KeyboardButton(text=FRIENDS_BUTTON)],
            [KeyboardButton(text=SEARCH_BUTTON), KeyboardButton(text="⚙️ Настройки")],
            [KeyboardButton(text="❤️ Поддержать разработчика")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Выбери, что показать",
    )


def search_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👤 Поиск по преподавателям", callback_data="search:teacher")],
        [InlineKeyboardButton(text="🎓 Поиск по группе", callback_data="search:group")],
    ])


def teacher_directory_keyboard(
    teachers: Sequence[TeacherEntry], page: int, page_count: int, *,
    table: bool = False, results_id: str | None = None,
) -> InlineKeyboardMarkup:
    rows = []
    prefix = f"search:teacher:match:{results_id}" if results_id else "search:teacher:open"
    for teacher in teachers:
        rest = len(teacher.subjects) - 1
        subject = f"← {teacher.subjects[0].strip()}"
        if rest:
            subject += f" +{rest}"
        callback_data = f"{prefix}:{teacher.id}:{page}"
        rows.append([
            InlineKeyboardButton(text=teacher.name, callback_data=callback_data),
            InlineKeyboardButton(text=subject, callback_data=callback_data),
        ])
    navigation_prefix = "search:teacher:table:page" if table else "search:teacher:page"
    if results_id:
        navigation_prefix = f"search:teacher:matches:{results_id}"
    navigation = directory_navigation(navigation_prefix, page, page_count)
    if navigation:
        rows.append(navigation)
    if not table:
        if TEACHER_TABLE_ENABLED and teachers and not results_id:
            rows.append([InlineKeyboardButton(
                text="Посмотреть в таблице", callback_data=f"search:teacher:table:{page}",
            )])
        rows.append([InlineKeyboardButton(
            text="⬅️ Ко всем преподавателям" if results_id else "🔍 К поиску",
            callback_data="search:teacher" if results_id else "search:menu",
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def directory_navigation(prefix: str, page: int, page_count: int) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton(text=text, callback_data=f"{prefix}:{target}")
        for text, target in (("⬅️ Назад", page - 1), ("Дальше ➡️", page + 1))
        if 0 <= target < page_count
    ]


def group_directory_keyboard(
    groups: Sequence[GroupEntry], page: int, page_count: int, *,
    results_id: str | None = None, scope: str = "search:group",
) -> InlineKeyboardMarkup:
    prefix = f"{scope}:match:{results_id}" if results_id else f"{scope}:open"
    buttons = [
        InlineKeyboardButton(text=group.name, callback_data=f"{prefix}:{group.id}:{page}")
        for group in groups
    ]
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    page_prefix = f"{scope}:matches:{results_id}" if results_id else f"{scope}:page"
    navigation = directory_navigation(page_prefix, page, page_count)
    if navigation:
        rows.append(navigation)
    if results_id:
        rows.append([InlineKeyboardButton(text="⬅️ Ко всем группам", callback_data=scope)])
    elif scope == "search:group":
        rows.append([InlineKeyboardButton(text="🔍 К поиску", callback_data="search:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def search_details_keyboard(
    page: int, selection_id: str | None = None, *, hidden_period: str | None = None,
    results_id: str | None = None, kind: str = "teacher",
) -> InlineKeyboardMarkup:
    rows = []
    if selection_id:
        rows.append([
            InlineKeyboardButton(
                text=text, callback_data=f"search:{kind}:schedule:{selection_id}:{period}",
            )
            for text, period in (("📚 Сегодня", "today"), ("🌙 Завтра", "tomorrow"), ("🗓 Неделя", "week"))
            if period != hidden_period
        ])
    back = f"search:{kind}:matches:{results_id}:{page}" if results_id else f"search:{kind}:page:{page}"
    rows.append([InlineKeyboardButton(
        text="⬅️ К группам" if kind == "group" else "⬅️ К преподавателям", callback_data=back,
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def donation_keyboard(donation_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📋 Скопировать номер (СБП)",
                    copy_text=CopyTextButton(
                        text="+79086047055",
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="💚 Поддержать (У кого Т-Банк)",
                    url=donation_url,
                ),
            ],
        ],
    )
