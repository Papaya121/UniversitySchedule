import re
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import blake2b

GROUP_CODE = r"[^\W\d_]+\d*-\d+-[^\W\d_]+(?:-[^\W\d_]+)*"
COMPLETE_GROUP_NAME = re.compile(rf"{GROUP_CODE}(?:_{GROUP_CODE})*")


def normalize_group(value: str) -> str:
    """Group identifiers on the university site are uppercase and contain no spaces."""
    return "".join(value.split()).upper().replace("–", "-").replace("—", "-")


def group_search_key(value: str) -> str:
    return normalize_group(value).replace("-", "")


@dataclass(frozen=True, slots=True)
class GroupEntry:
    id: str
    name: str


@dataclass(frozen=True, slots=True)
class GroupIndex:
    entries: tuple[GroupEntry, ...]
    by_id: dict[str, GroupEntry]
    search_names: tuple[tuple[str, GroupEntry], ...]

    @classmethod
    def build(cls, names: Iterable[str]) -> "GroupIndex":
        entries = tuple(
            GroupEntry(blake2b(name.encode(), digest_size=12).hexdigest(), name)
            for name in dict.fromkeys(map(normalize_group, names)) if name
        )
        return cls(
            entries, {group.id: group for group in entries},
            tuple((group_search_key(group.name), group) for group in entries),
        )

    def find(self, query: str) -> tuple[GroupEntry, ...]:
        name = normalize_group(query)
        key = group_search_key(name)
        if len(key) < 2:
            return ()
        matches = tuple(group for search_name, group in self.search_names if key in search_name)
        exact = next((group for group in matches if group.name == name), None)
        return (exact,) if exact else matches
