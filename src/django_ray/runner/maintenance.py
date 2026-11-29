"""Finite candidate pages for advisory worker maintenance scans.

This bounds candidate materialization, not database execution time or the
payloads subsequently needed by an authoritative lifecycle operation.
"""

from __future__ import annotations

import copy
from bisect import bisect_left, bisect_right, insort_left
from collections.abc import Mapping
from dataclasses import dataclass
from heapq import nsmallest
from typing import Any, cast

from django.db.models import Case, F, Func, TextField, Value, When
from django.db.models.functions import Cast, Substr
from django.db.models.lookups import Exact

MAINTENANCE_PAGE_SIZE = 32
MAINTENANCE_CONTINUATION_SECONDS = 0.1
_ACTIVE_KEY_BLOCK_LOAD = 64
_ACTIVE_KEY_BLOCK_SPLIT = _ACTIVE_KEY_BLOCK_LOAD * 2
_ACTIVE_KEY_BLOCK_MERGE_MIN = _ACTIVE_KEY_BLOCK_LOAD // 4
_MISSING = object()


class IndexedActiveTaskMap(dict[int, str]):
    """Dict of tracked Ray Job task PKs backed by a sorted leaf-block key index.

    Preserves native ``dict`` semantics and equality while bounding local active
    key selection to ``O(log N + page_size)`` per turn instead of scanning all
    active keys with ``heapq.nsmallest`` and ``max`` on every turn.
    """

    __slots__ = ("_blocks", "_block_maxes")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._blocks: list[list[int]] = []
        self._block_maxes: list[int] = []
        if self:
            self._rebuild_index()

    def _rebuild_index(self) -> None:
        keys = sorted(self.keys())
        step = _ACTIVE_KEY_BLOCK_LOAD
        self._blocks = [keys[i : i + step] for i in range(0, len(keys), step)]
        self._block_maxes = [block[-1] for block in self._blocks]

    def _index_add(self, key: int) -> None:
        if not self._blocks:
            self._blocks.append([key])
            self._block_maxes.append(key)
            return
        block_idx = bisect_left(self._block_maxes, key)
        if block_idx == len(self._blocks):
            block_idx -= 1
            block = self._blocks[block_idx]
            block.append(key)
            self._block_maxes[block_idx] = key
        else:
            block = self._blocks[block_idx]
            insort_left(block, key)
        if len(block) >= _ACTIVE_KEY_BLOCK_SPLIT:
            mid = len(block) >> 1
            right = block[mid:]
            del block[mid:]
            self._block_maxes[block_idx] = block[-1]
            self._blocks.insert(block_idx + 1, right)
            self._block_maxes.insert(block_idx + 1, right[-1])

    def _index_remove(self, key: int) -> None:
        block_idx = bisect_left(self._block_maxes, key)
        block = self._blocks[block_idx]
        pos = bisect_left(block, key)
        del block[pos]
        if not block:
            del self._blocks[block_idx]
            del self._block_maxes[block_idx]
            return
        self._block_maxes[block_idx] = block[-1]
        if len(block) < _ACTIVE_KEY_BLOCK_MERGE_MIN:
            if (
                block_idx + 1 < len(self._blocks)
                and len(block) + len(self._blocks[block_idx + 1]) <= _ACTIVE_KEY_BLOCK_LOAD
            ):
                block.extend(self._blocks[block_idx + 1])
                self._block_maxes[block_idx] = block[-1]
                del self._blocks[block_idx + 1]
                del self._block_maxes[block_idx + 1]
            elif (
                block_idx > 0
                and len(self._blocks[block_idx - 1]) + len(block) <= _ACTIVE_KEY_BLOCK_LOAD
            ):
                prev = self._blocks[block_idx - 1]
                prev.extend(block)
                self._block_maxes[block_idx - 1] = prev[-1]
                del self._blocks[block_idx]
                del self._block_maxes[block_idx]

    def __setitem__(self, key: int, value: str) -> None:
        is_new = key not in self
        if is_new:
            self._index_add(key)
        super().__setitem__(key, value)

    def __delitem__(self, key: int) -> None:
        super().__delitem__(key)
        self._index_remove(key)

    def pop(self, key: Any, *args: Any) -> Any:
        if len(args) > 1:
            raise TypeError(f"pop expected at most 2 arguments, got {1 + len(args)}")
        if key in self:
            value = super().pop(key)
            self._index_remove(key)
            return value
        if args:
            return args[0]
        raise KeyError(key)

    def popitem(self) -> tuple[int, str]:
        key, value = super().popitem()
        self._index_remove(key)
        return key, value

    def clear(self) -> None:
        super().clear()
        self._blocks.clear()
        self._block_maxes.clear()

    def setdefault(self, key: int, default: Any = None) -> Any:
        if key in self:
            return self[key]
        self[key] = default
        return default

    def update(self, *args: Any, **kwargs: Any) -> None:
        if not args and not kwargs:
            return
        staging = cast(dict[int, str], dict(*args, **kwargs))
        if not staging:
            return
        if not self or len(staging) >= _ACTIVE_KEY_BLOCK_LOAD:
            sorted_keys = sorted(self.keys() | staging.keys())
            super().update(staging)
            step = _ACTIVE_KEY_BLOCK_LOAD
            self._blocks = [sorted_keys[i : i + step] for i in range(0, len(sorted_keys), step)]
            self._block_maxes = [block[-1] for block in self._blocks]
            return
        for key, value in staging.items():
            self[key] = value

    def __ior__(self, other: Any) -> IndexedActiveTaskMap:
        self.update(other)
        return self

    def copy(self) -> IndexedActiveTaskMap:
        cloned = IndexedActiveTaskMap.__new__(IndexedActiveTaskMap)
        dict.update(cloned, self)
        cloned._blocks = [block.copy() for block in self._blocks]
        cloned._block_maxes = self._block_maxes.copy()
        return cloned

    __copy__ = copy

    def __deepcopy__(self, memo: dict[int, Any]) -> IndexedActiveTaskMap:
        cloned = IndexedActiveTaskMap(
            {copy.deepcopy(k, memo): copy.deepcopy(v, memo) for k, v in self.items()}
        )
        memo[id(self)] = cloned
        return cloned

    def max_key(self) -> int:
        if not self._block_maxes:
            raise ValueError("active task map is empty")
        return self._block_maxes[-1]

    def smallest(self, limit: int) -> list[int]:
        if limit <= 0 or not self._blocks:
            return []
        result: list[int] = []
        for block in self._blocks:
            remaining = limit - len(result)
            if remaining <= 0:
                break
            result.extend(block[:remaining])
        return result

    def range_after(self, *, after: int, max_inclusive: int, limit: int) -> list[int]:
        if limit <= 0 or not self._blocks or after >= max_inclusive:
            return []
        block_idx = bisect_right(self._block_maxes, after)
        if block_idx >= len(self._blocks):
            return []
        pos = bisect_right(self._blocks[block_idx], after)
        result: list[int] = []
        block_count = len(self._blocks)
        while block_idx < block_count and len(result) < limit:
            block = self._blocks[block_idx]
            block_max = self._block_maxes[block_idx]
            remaining = limit - len(result)
            if block_max <= max_inclusive:
                result.extend(block[pos : pos + remaining])
                if block_max == max_inclusive:
                    break
            else:
                stop = bisect_right(block, max_inclusive, lo=pos)
                if stop > pos:
                    result.extend(block[pos : min(stop, pos + remaining)])
                break
            block_idx += 1
            pos = 0
        return result


@dataclass(frozen=True, slots=True)
class ActiveTaskPageSelection:
    """One bounded page selected from local active Ray Job tracking."""

    task_ids: list[int]
    cycle_end: int
    wrapped: bool
    has_more: bool


def select_active_task_page(
    active_tasks: Mapping[int, Any],
    *,
    cursor: int,
    cycle_end: int,
    page_size: int = MAINTENANCE_PAGE_SIZE,
    detect_more: bool = True,
) -> ActiveTaskPageSelection:
    """Select up to ``page_size`` active keys in ``(cursor, cycle_end]``, wrapping cleanly."""
    if not active_tasks or page_size <= 0:
        return ActiveTaskPageSelection([], cycle_end, False, False)
    fetch_limit = page_size + 1 if detect_more else page_size
    if isinstance(active_tasks, IndexedActiveTaskMap):
        raw = active_tasks.range_after(
            after=cursor,
            max_inclusive=cycle_end,
            limit=fetch_limit,
        )
        if raw:
            wrapped = False
            next_cycle_end = cycle_end
        else:
            wrapped = True
            next_cycle_end = active_tasks.max_key()
            raw = active_tasks.smallest(fetch_limit)
    else:
        raw = nsmallest(
            fetch_limit,
            (pk for pk in active_tasks if cursor < pk <= cycle_end),
        )
        if raw:
            wrapped = False
            next_cycle_end = cycle_end
        else:
            wrapped = True
            next_cycle_end = max(active_tasks)
            raw = nsmallest(fetch_limit, active_tasks)
    has_more = detect_more and len(raw) > page_size
    return ActiveTaskPageSelection(raw[:page_size], next_cycle_end, wrapped, has_more)


class _MaintenanceIdentity(Func):
    """Select storage guards using the connection that compiles the query."""

    def __init__(self, field):
        super().__init__(F(field), output_field=TextField())

    def bounded(self):
        return Substr(Cast(self.get_source_expressions()[0], TextField()), 1, 21)

    def as_sql(
        self, compiler, connection, function=None, template=None, arg_joiner=None, **extra_context
    ):
        return compiler.compile(self.bounded())

    def as_sqlite(self, compiler, connection, **extra_context):
        # SQLite CASE is lazy: reject BLOB/TEXT storage before CAST can expose
        # invalid UTF-8 to the driver, without hydrating the malformed cell.
        return compiler.compile(
            Case(
                When(
                    Exact(
                        Func(
                            self.get_source_expressions()[0],
                            function="TYPEOF",
                            output_field=TextField(),
                        ),
                        Value("integer"),
                    ),
                    then=self.bounded(),
                ),
                default=Value(None),
                output_field=TextField(),
            )
        )


@dataclass(frozen=True, slots=True)
class MaintenanceCandidate:
    pk: int
    attempt_number: int
    execution_generation: int
    execution_protocol_version: int
    owner: str | None
    owner_complete: bool
    identity_complete: bool = True

    @property
    def usable(self) -> bool:
        return (
            self.identity_complete
            and self.owner_complete
            and (self.owner is None or (type(self.owner) is str and len(self.owner) <= 255))
        )

    def filters(self) -> dict[str, Any]:
        return {
            "pk": self.pk,
            "attempt_number": self.attempt_number,
            "execution_generation": self.execution_generation,
            "execution_protocol_version": self.execution_protocol_version,
            "claimed_by_worker": self.owner,
        }


@dataclass(slots=True)
class MaintenanceScan:
    scope: tuple | None = None
    after: int | None = None
    high_water: int | None = None
    page_end: int | None = None
    page_has_more: bool = False
    pending: bool = False

    def page(self, queryset, *, scope: tuple) -> list[MaintenanceCandidate]:
        if self.scope != scope:
            self.scope = scope
            self.after = self.high_water = None
        if self.high_water is None:
            self.high_water = queryset.order_by("-pk").values_list("pk", flat=True).first()
        if self.high_water is None:
            self.pending = False
            return []
        window = queryset.filter(pk__lte=self.high_water)
        if self.after is not None:
            window = window.filter(pk__gt=self.after)
        # SQLite does not enforce varchar lengths. Never materialize an entire
        # corrupt owner, or use its truncated prefix as ownership authority.
        identity_fields = ("attempt_number", "execution_generation", "execution_protocol_version")
        for field in identity_fields:
            # Integer affinity is not a type guarantee on SQLite. A malformed
            # text cell must not turn this small projection into a payload read.
            window = window.annotate(**{f"_maintenance_{field}": _MaintenanceIdentity(field)})
        rows = list(
            window.order_by("pk")
            .annotate(_maintenance_owner=Substr("claimed_by_worker", 1, 256))
            .annotate(
                _maintenance_owner_complete=Case(
                    When(claimed_by_worker__isnull=True, then=Value(True)),
                    When(claimed_by_worker=F("_maintenance_owner"), then=Value(True)),
                    default=Value(False),
                )
            )
            .values_list(
                "pk",
                "_maintenance_attempt_number",
                "_maintenance_execution_generation",
                "_maintenance_execution_protocol_version",
                "_maintenance_owner",
                "_maintenance_owner_complete",
            )[: MAINTENANCE_PAGE_SIZE + 1]
        )
        self.page_has_more = len(rows) > MAINTENANCE_PAGE_SIZE
        selected = rows[:MAINTENANCE_PAGE_SIZE]
        self.page_end = selected[-1][0] if selected else None
        self.pending = bool(selected)
        if not selected:
            self.after = self.high_water = None
        candidates = []
        for pk, *values, owner, owner_complete in selected:
            valid = all(
                type(value) is str
                and value.isascii()
                and value.isdecimal()
                and len(value) <= 19
                and int(value) <= 2**63 - 1
                for value in values
            )
            numbers = [int(value) for value in values] if valid else [0, 0, 0]
            candidates.append(MaintenanceCandidate(pk, *numbers, owner, owner_complete, valid))
        return candidates

    def advance(self, candidate: MaintenanceCandidate) -> None:
        """Consider skipped/errors too, but never skip an unvisited suffix."""
        self.after = candidate.pk
        if candidate.pk == self.page_end and not self.page_has_more:
            self.after = self.high_water = None
            self.pending = False
