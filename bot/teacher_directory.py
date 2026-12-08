import re
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, time
from hashlib import blake2b

from bot.models import DaySchedule, Lesson


LESSON_KIND = re.compile(r"^(пр|лаб|лек)(?:\.\s*|\s+)(.+)$", re.IGNORECASE)
TEACHER_NAME = re.compile(
    r"(?P<surname>[^\W\d_]+(?:[-'’ ][^\W\d_]+)*) +"
    r"(?P<first>[^\W\d_])\.? *(?P<second>[^\W\d_])\.?"
)


def teacher_name_variants(value: str) -> tuple[str, ...]:
    name = value.strip()
    if not 2 <= len(name) <= 100 or len(name.splitlines()) != 1:
        return ()
    match = TEACHER_NAME.fullmatch(" ".join(name.split()))
    if match is None:
        return ()
    surname = match["surname"].title()
    first, second = match["first"].upper(), match["second"].upper()
    return tuple(dict.fromkeys((name, f"{surname} {first}.{second}.", f"{surname} {first}. {second}.")))


@dataclass(frozen=True, slots=True)
class TeacherEntry:
    id: str
    name: str
    subjects: tuple[str, ...]
    days: tuple[DaySchedule, ...]


def teacher_search_key(value: str) -> str:
    return "".join(char for char in value.casefold() if char.isalpha()).replace("ё", "е")


@dataclass(frozen=True, slots=True)
class TeacherIndex:
    entries: tuple[TeacherEntry, ...]
    by_id: dict[str, TeacherEntry]
    search_names: tuple[tuple[str, int], ...]
    group_teachers: dict[tuple[str, int | None], set[str]]

    @classmethod
    def build(cls, teachers: Iterable[TeacherEntry], clicks: Mapping[str, int]) -> "TeacherIndex":
        entries = tuple(sorted(teachers, key=lambda teacher: (
            -clicks.get(teacher.id, 0), -sum(len(day.lessons) for day in teacher.days),
            teacher.name.casefold(), teacher.id,
        )))
        group_teachers = defaultdict(set)
        for teacher in entries:
            for day in teacher.days:
                for lesson in day.lessons:
                    for group in lesson.groups:
                        group_teachers[group.casefold(), lesson.subgroup].add(teacher.id)
        return cls(
            entries, {teacher.id: teacher for teacher in entries},
            tuple(sorted((teacher_search_key(teacher.name), index) for index, teacher in enumerate(entries))),
            dict(group_teachers),
        )

    def find(self, query: str) -> tuple[TeacherEntry, ...]:
        key = teacher_search_key(query)
        if len(key) < 2:
            return ()
        start = bisect_left(self.search_names, (key, -1))
        matches = []
        for index in range(start, len(self.search_names)):
            name, rank = self.search_names[index]
            if not name.startswith(key):
                break
            matches.append(rank)
        return tuple(self.entries[rank] for rank in sorted(matches))


def build_teacher_directory(
    schedules: Iterable[tuple[str, DaySchedule]],
) -> list[TeacherEntry]:
    teacher_names: dict[str, str] = {}
    subject_names: dict[str, str] = {}
    subject_teachers: dict[str, dict[str, set[str]]] = defaultdict(dict)
    teacher_subjects: dict[str, set[str]] = defaultdict(set)
    lessons: dict[str, dict[tuple[date, time, time, str, str, int | None, str], Lesson]] = (
        defaultdict(dict)
    )

    for group, schedule in schedules:
        for lesson in schedule.lessons:
            name = " ".join((lesson.teacher or "").split())
            if not name:
                continue
            name_key = re.sub(r"\.\s*", ".", name.casefold())
            teacher_id = blake2b(name_key.encode(), digest_size=12).hexdigest()
            teacher_names.setdefault(teacher_id, name)

            subject = " ".join(lesson.subject.split())
            kind = ""
            if match := LESSON_KIND.match(subject):
                kind, subject = match[1].casefold(), match[2]
            subject_key = subject.casefold()
            subject_names.setdefault(subject_key, subject)
            kinds = subject_teachers[subject_key].setdefault(teacher_id, set())
            if kind:
                kinds.add(kind)
            teacher_subjects[teacher_id].add(subject_key)

            key = (
                schedule.day, lesson.starts_at, lesson.ends_at, subject_key, kind,
                lesson.subgroup, (lesson.room or "").casefold(),
            )
            previous = lessons[teacher_id].get(key)
            groups = tuple(sorted(set(lesson.groups) | {group}))
            if previous:
                groups = tuple(sorted(set(previous.groups) | set(groups)))
            lessons[teacher_id][key] = replace(previous or lesson, groups=groups)

    directory = []
    for teacher_id in teacher_names:
        subjects = []
        for subject_key in sorted(teacher_subjects[teacher_id]):
            assignments = subject_teachers[subject_key]
            kinds = assignments[teacher_id]
            subject = subject_names[subject_key]
            if len(kinds) == 1 and any(
                other_kinds - kinds
                for other_id, other_kinds in assignments.items()
                if other_id != teacher_id
            ):
                subject = f"{next(iter(kinds))}. {subject}"
            subjects.append(subject)

        by_day: dict[date, list[Lesson]] = defaultdict(list)
        for key, lesson in lessons[teacher_id].items():
            by_day[key[0]].append(lesson)
        days = tuple(
            DaySchedule(day, tuple(sorted(items, key=lambda lesson: lesson.starts_at)))
            for day, items in sorted(by_day.items())
        )
        directory.append(TeacherEntry(teacher_id, teacher_names[teacher_id], tuple(subjects), days))

    return directory
