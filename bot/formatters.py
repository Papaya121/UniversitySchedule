import html
from datetime import date, datetime, time, timedelta

from bot.models import DaySchedule, Lesson
from bot.teacher_directory import TeacherEntry

EMPTY_SCHEDULE_TEXT = "🌿 Пар нет — можно выдохнуть!"

MONTHS = (
    "", "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
WEEKDAYS = (
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
)


def human_date(day: date) -> str:
    return f"{day.day} {MONTHS[day.month]}, {WEEKDAYS[day.weekday()]}"


def format_teacher_table(teachers: list[TeacherEntry], page: int, page_count: int) -> str:
    rows = []
    for teacher in teachers:
        name = html.escape(teacher.name)
        subjects = "<br>".join(html.escape(subject) for subject in teacher.subjects)
        callback_data = f"search:teacher:open:{teacher.id}:{page}:table"
        rows.append(
            '<tr><td align="left">'
            f'<tg-button type="callback_data" style="link" data="{callback_data}">{name}</tg-button>'
            f'</td><td align="right">{subjects}</td></tr>'
        )
    return (
        f"<p><b>👤 Преподаватели</b><br>Страница {page + 1} из {page_count}</p>"
        '<table compact striped><tr><th align="left">Преподаватель</th>'
        f'<th align="right">Предмет</th></tr>{"".join(rows)}</table>'
    )


def format_shared_groups(
    lesson: Lesson, show_shared_groups: bool = True, *, include_single_group: bool = False,
) -> str:
    if not show_shared_groups or len(lesson.groups) < (1 if include_single_group else 2):
        return ""
    return "👥 Группы:\n" + "\n".join(
        f"• {html.escape(group)}" for group in lesson.groups
    )


def format_lesson_subject(
    lesson: Lesson, show_subgroups: bool = False, *, bold_subject: bool = False,
) -> str:
    subject = html.escape(lesson.subject)
    label = f"{lesson.subgroup} п.г. " if show_subgroups and lesson.subgroup is not None else ""
    if bold_subject:
        return f"<b>{label}{subject}</b>"
    return f"<b>{label.rstrip()}</b> {subject}" if label else subject


def format_schedule(
    schedule: DaySchedule, title: str | None = None,
    show_shared_groups: bool = True,
    *, now: datetime | None = None, highlight_current: bool = True,
    weekly: bool = False, show_subgroups: bool = False, include_single_group: bool = False,
    empty_text: str = EMPTY_SCHEDULE_TEXT, highlight_for: tuple[str, int] | None = None,
    schedule_group: str | None = None,
) -> str:
    highlight_day = bool(
        highlight_current and weekly and now and schedule.day == now.date()
    )
    highlighted = set()
    if highlight_current and not weekly and now and schedule.day == now.date():
        current_time = now.time()
        highlighted = {
            index for index, lesson in enumerate(schedule.lessons)
            if lesson.starts_at <= current_time < lesson.ends_at
        }
        if not highlighted:
            upcoming = [
                lesson.starts_at for lesson in schedule.lessons
                if lesson.starts_at > current_time
            ]
            if upcoming:
                next_start = min(upcoming)
                first_start = min(lesson.starts_at for lesson in schedule.lessons)
                until_next = datetime.combine(schedule.day, next_start, tzinfo=now.tzinfo) - now
                if next_start != first_start or until_next <= timedelta(minutes=30):
                    highlighted = {
                        index for index, lesson in enumerate(schedule.lessons)
                        if lesson.starts_at == next_start
                    }
    if highlight_for and not highlight_day:
        group, subgroup = highlight_for
        group_key = group.casefold()
        same_group = schedule_group is not None and schedule_group.casefold() == group_key
        matching = {
            lesson for lesson in schedule.for_subgroup(subgroup).lessons
            if same_group or any(name.casefold() == group_key for name in lesson.groups)
        }
        highlighted.update(
            index for index, lesson in enumerate(schedule.lessons) if lesson in matching
        )

    def finish() -> str:
        text = "\n".join(lines)
        if highlight_day:
            return "<b>" + text.replace("<b>", "").replace("</b>", "") + "</b>"
        return text

    heading = title or "Расписание"
    lines = [f"<b>{html.escape(heading)}</b>", f"<i>{human_date(schedule.day)}</i>", ""]
    if not schedule.lessons:
        lines.append(empty_text)
        return finish()

    pair_numbers: dict[tuple[time, time], int] = {}
    for index, lesson in enumerate(schedule.lessons):
        interval = (lesson.starts_at, lesson.ends_at)
        pair_number = pair_numbers.setdefault(interval, len(pair_numbers) + 1)
        block_start = len(lines)
        time_range = f"{lesson.starts_at:%H:%M}–{lesson.ends_at:%H:%M}"
        subject = format_lesson_subject(lesson, show_subgroups)
        lines.append(f"<b>{pair_number}. {time_range}</b>  {subject}")
        group_text = format_shared_groups(
            lesson, show_shared_groups, include_single_group=include_single_group,
        )
        if group_text:
            lines.append(group_text)
        details: list[str] = []
        if lesson.room:
            details.append(f"📍 {html.escape(lesson.room)}")
        if lesson.teacher:
            details.append(f"👤 {html.escape(lesson.teacher)}")
        if details:
            lines.append(" · ".join(details))
        if index in highlighted:
            block = "\n".join(lines[block_start:])
            lines[block_start:] = [
                "<b>" + block.replace("<b>", "").replace("</b>", "") + "</b>"
            ]
        lines.append("")
    lines.append(f"Всего пар: <b>{len(pair_numbers)}</b>")
    return finish()


def format_search_details(
    name: str, subjects: tuple[str, ...] = (), *, kind: str = "teacher",
) -> str:
    icon = "🎓" if kind == "group" else "👤"
    heading = f"{icon} <b>{html.escape(name)}</b>\n\n"
    if subjects:
        heading += "\n".join(f"• {html.escape(subject)}" for subject in subjects) + "\n\n"
    return heading + "Выбери, за какой день или неделю показать расписание."


def format_change(
    schedule: DaySchedule, show_shared_groups: bool = True, *, show_subgroups: bool = False,
) -> str:
    return "🔔 <b>Расписание изменилось</b>\n\n" + format_schedule(
        schedule, "Актуальная версия", show_shared_groups, show_subgroups=show_subgroups,
    )


def format_new_schedule_period(days: list[date]) -> str:
    ordered = sorted(set(days))
    first = ordered[0]
    last = ordered[-1]
    if first == last:
        period = f"{first.day} {MONTHS[first.month]}"
    elif first.month == last.month and first.year == last.year:
        period = f"{first.day}–{last.day} {MONTHS[first.month]}"
    else:
        period = (
            f"{first.day} {MONTHS[first.month]} – "
            f"{last.day} {MONTHS[last.month]}"
        )
    return (
        "📚 <b>Добавлено новое расписание</b>\n\n"
        f"Появились пары на период <b>{period}</b>.\n"
        "Открой раздел «🗓 Неделя», чтобы посмотреть подробности."
    )
