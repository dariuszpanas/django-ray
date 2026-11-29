"""Unit tests for bounded O(log N + page_size) active Ray Job key selection (#718)."""

from __future__ import annotations

import copy
import sys
from heapq import nsmallest
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from django_ray.execution_protocol import ExecutionProtocolRange
from django_ray.management.commands.django_ray_worker import Command
from django_ray.models import RayTaskExecution, TaskState
from django_ray.runner.maintenance import (
    _ACTIVE_KEY_BLOCK_SPLIT,
    MAINTENANCE_PAGE_SIZE,
    ActiveTaskPageSelection,
    IndexedActiveTaskMap,
    select_active_task_page,
)

PROTOCOLS = ExecutionProtocolRange(1, 2)


class _ComparisonCounter:
    def __init__(self) -> None:
        self.count = 0


class _CountedKey(int):
    """Integer key that records ordering comparisons performed during selection."""

    _counter: _ComparisonCounter

    def __new__(cls, value: int, counter: _ComparisonCounter) -> _CountedKey:
        obj = super().__new__(cls, value)
        obj._counter = counter
        return obj

    def __lt__(self, other: object) -> bool:
        self._counter.count += 1
        return int.__lt__(self, other)  # type: ignore[arg-type]

    def __le__(self, other: object) -> bool:
        self._counter.count += 1
        return int.__le__(self, other)  # type: ignore[arg-type]

    def __gt__(self, other: object) -> bool:
        self._counter.count += 1
        return int.__gt__(self, other)  # type: ignore[arg-type]

    def __ge__(self, other: object) -> bool:
        self._counter.count += 1
        return int.__ge__(self, other)  # type: ignore[arg-type]


def _assert_index_invariants(mapping: IndexedActiveTaskMap) -> None:
    expected_keys = sorted(mapping.keys())
    flattened = [key for block in mapping._blocks for key in block]
    assert flattened == expected_keys
    assert len(mapping._blocks) == len(mapping._block_maxes)
    if not expected_keys:
        assert mapping._blocks == []
        assert mapping._block_maxes == []
        with pytest.raises(ValueError, match="empty"):
            mapping.max_key()
        return
    for index, (block, block_max) in enumerate(
        zip(mapping._blocks, mapping._block_maxes, strict=True)
    ):
        assert 1 <= len(block) < _ACTIVE_KEY_BLOCK_SPLIT
        assert block == sorted(set(block))
        assert block[-1] == block_max
        if index > 0:
            assert mapping._block_maxes[index - 1] < block[0]
    assert mapping.max_key() == expected_keys[-1]


def _reference_select(
    plain: dict[int, str],
    *,
    cursor: int,
    cycle_end: int,
    page_size: int = MAINTENANCE_PAGE_SIZE,
    detect_more: bool = True,
) -> ActiveTaskPageSelection:
    if not plain or page_size <= 0:
        return ActiveTaskPageSelection([], cycle_end, False, False)
    fetch_limit = page_size + 1 if detect_more else page_size
    raw = nsmallest(fetch_limit, (pk for pk in plain if cursor < pk <= cycle_end))
    if raw:
        wrapped = False
        next_cycle_end = cycle_end
    else:
        wrapped = True
        next_cycle_end = max(plain)
        raw = nsmallest(fetch_limit, plain)
    return ActiveTaskPageSelection(
        raw[:page_size],
        next_cycle_end,
        wrapped,
        detect_more and len(raw) > page_size,
    )


def _sweep_selector(
    active_tasks: dict[int, str],
    *,
    detect_more: bool,
    turns: int,
) -> list[tuple[list[int], int, bool, bool]]:
    cursor = 0
    cycle_end = 0
    observed: list[tuple[list[int], int, bool, bool]] = []
    for _ in range(turns):
        selection = select_active_task_page(
            active_tasks,
            cursor=cursor,
            cycle_end=cycle_end,
            page_size=MAINTENANCE_PAGE_SIZE,
            detect_more=detect_more,
        )
        if selection.wrapped:
            cursor = 0
            cycle_end = selection.cycle_end
        if selection.task_ids:
            cursor = selection.task_ids[-1]
        observed.append(
            (selection.task_ids, selection.cycle_end, selection.wrapped, selection.has_more)
        )
    return observed


def test_indexed_active_task_map_dict_contract_and_index_invariants() -> None:
    mapping = IndexedActiveTaskMap({30: "j30", 10: "j10", 20: "j20"})
    assert isinstance(mapping, dict)
    assert mapping == {10: "j10", 20: "j20", 30: "j30"}
    _assert_index_invariants(mapping)

    # Insert new key and overwrite existing key without duplicating index entries.
    mapping[25] = "j25"
    mapping[20] = "j20-updated"
    assert mapping[20] == "j20-updated"
    _assert_index_invariants(mapping)

    # setdefault hit and miss.
    assert mapping.setdefault(20, "ignored") == "j20-updated"
    assert mapping.setdefault(5, "j5") == "j5"
    _assert_index_invariants(mapping)

    # pop existing, missing with default, missing without default, too many args.
    assert mapping.pop(25) == "j25"
    assert mapping.pop(999, None) is None
    with pytest.raises(KeyError):
        mapping.pop(999)
    with pytest.raises(TypeError, match="at most 2 arguments"):
        mapping.pop(10, None, "extra")
    _assert_index_invariants(mapping)

    # del existing and missing.
    del mapping[10]
    with pytest.raises(KeyError):
        del mapping[10]
    _assert_index_invariants(mapping)

    # popitem removes exact key from index too.
    popped_key, _ = mapping.popitem()
    assert popped_key not in mapping
    _assert_index_invariants(mapping)

    # Small update, empty update, bulk update, and |= merge.
    mapping.update()
    mapping.update({})
    mapping.update([(1, "j1"), (2, "j2")])
    _assert_index_invariants(mapping)
    mapping.update({k: f"j{k}" for k in range(100, 220)})
    _assert_index_invariants(mapping)
    mapping |= {500: "j500", 1: "j1-v2"}
    assert mapping[1] == "j1-v2"
    _assert_index_invariants(mapping)

    # Shallow and deep copies preserve independent valid indexes.
    shallow = mapping.copy()
    copied = copy.copy(mapping)
    deep = copy.deepcopy(mapping)
    for clone in (shallow, copied, deep):
        assert isinstance(clone, IndexedActiveTaskMap)
        assert clone == mapping
        _assert_index_invariants(clone)
    shallow[9999] = "only-shallow"
    assert 9999 not in mapping
    _assert_index_invariants(shallow)
    _assert_index_invariants(mapping)

    # clear releases every index entry.
    mapping.clear()
    assert mapping == {}
    _assert_index_invariants(mapping)


def test_indexed_active_task_map_maintains_block_density_under_churn() -> None:
    mapping = IndexedActiveTaskMap()
    # Interleaved ascending and descending inserts trigger repeated splits.
    for offset in range(500):
        mapping[offset * 2 + 1] = f"odd-{offset}"
        mapping[2000 - offset * 2] = f"even-{offset}"
    _assert_index_invariants(mapping)
    assert len(mapping) == 1000

    # Delete 95% of entries across every block to exercise both right and left merges.
    survivors = set(sorted(mapping.keys())[::20])
    for key in list(mapping.keys()):
        if key not in survivors:
            del mapping[key]
    _assert_index_invariants(mapping)
    assert len(mapping) == len(survivors) == 50
    # Adjacent block merging keeps sparse remnants compacted instead of 1-key blocks.
    assert len(mapping._blocks) <= 4

    # Re-insert and drain completely via popitem/pop to verify zero retained blocks.
    for key in range(3000, 3300):
        mapping[key] = f"re-{key}"
    _assert_index_invariants(mapping)
    while mapping:
        mapping.popitem()
    _assert_index_invariants(mapping)
    assert mapping._blocks == []
    assert mapping._block_maxes == []


def test_indexed_active_task_map_exception_safety_on_incomparable_key() -> None:
    mapping = IndexedActiveTaskMap({10: "j10", 20: "j20"})
    with pytest.raises(TypeError):
        mapping["bad-key"] = "oops"  # type: ignore[index]
    assert mapping == {10: "j10", 20: "j20"}
    _assert_index_invariants(mapping)

    large_bad = {i: f"j{i}" for i in range(100)}
    large_bad["bad-key"] = "oops"  # type: ignore[index]
    with pytest.raises(TypeError):
        mapping.update(large_bad)
    assert mapping == {10: "j10", 20: "j20"}
    _assert_index_invariants(mapping)


def test_indexed_active_task_map_range_after_and_smallest_edge_cases() -> None:
    empty = IndexedActiveTaskMap()
    assert empty.smallest(32) == []
    assert empty.range_after(after=0, max_inclusive=100, limit=32) == []
    assert select_active_task_page(empty, cursor=0, cycle_end=0) == ActiveTaskPageSelection(
        [], 0, False, False
    )

    mapping = IndexedActiveTaskMap({k: f"j{k}" for k in range(10, 2000, 10)})
    assert mapping.smallest(0) == []
    assert mapping.range_after(after=0, max_inclusive=100, limit=0) == []
    assert mapping.range_after(after=50, max_inclusive=50, limit=10) == []
    assert mapping.range_after(after=2000, max_inclusive=3000, limit=10) == []
    assert mapping.range_after(after=0, max_inclusive=5, limit=10) == []

    # Exact block boundary hit for `after` and `max_inclusive`.
    first_block_max = mapping._block_maxes[0]
    assert mapping.range_after(
        after=first_block_max - 20, max_inclusive=first_block_max, limit=10
    ) == [first_block_max - 10, first_block_max]
    assert mapping.range_after(
        after=first_block_max, max_inclusive=first_block_max + 20, limit=10
    ) == [first_block_max + 10, first_block_max + 20]
    # Gap between blocks where after == block_max and max_inclusive < next_block[0].
    assert (
        mapping.range_after(after=first_block_max, max_inclusive=first_block_max + 5, limit=10)
        == []
    )
    # Multi-block span for smallest().
    assert mapping.smallest(150) == sorted(mapping.keys())[:150]
    assert select_active_task_page(
        mapping, cursor=0, cycle_end=100, page_size=0
    ) == ActiveTaskPageSelection([], 100, False, False)


@pytest.mark.parametrize("population", [0, 1, 31, 32, 33, 64, 256, 1024])
@pytest.mark.parametrize("sparse", [False, True])
@pytest.mark.parametrize("reverse_insert", [False, True])
@pytest.mark.parametrize("detect_more", [True, False])
def test_selector_matches_reference_nsmallest_across_stable_matrix(
    population: int,
    sparse: bool,
    reverse_insert: bool,
    detect_more: bool,
) -> None:
    keys = [(i + 1) * (17 if sparse else 1) for i in range(population)]
    if reverse_insert:
        keys.reverse()
    plain = {pk: f"raysubmit_{pk}" for pk in keys}
    indexed = IndexedActiveTaskMap()
    for pk in keys:
        indexed[pk] = f"raysubmit_{pk}"
    _assert_index_invariants(indexed)

    # Full sweep plus wrap turn into the second cycle.
    pages_per_cycle = max(1, (population + MAINTENANCE_PAGE_SIZE - 1) // MAINTENANCE_PAGE_SIZE)
    turns = pages_per_cycle + 1
    expected = _sweep_selector(plain, detect_more=detect_more, turns=turns)
    actual_indexed = _sweep_selector(indexed, detect_more=detect_more, turns=turns)
    actual_plain_fallback = _sweep_selector(plain, detect_more=detect_more, turns=turns)

    assert actual_indexed == expected
    assert actual_plain_fallback == expected


@pytest.mark.parametrize(
    "mutation",
    [
        "insert_beyond_cycle_end",
        "insert_behind_cursor",
        "insert_inside_remaining_window",
        "delete_unseen_tail_key",
        "delete_high_water_and_remaining_tail",
    ],
)
def test_selector_matches_reference_nsmallest_under_between_page_mutations(
    mutation: str,
) -> None:
    initial_keys = [i * 10 for i in range(1, 65)]  # 64 keys: 10..640
    plain = {pk: f"raysubmit_{pk}" for pk in initial_keys}
    indexed = IndexedActiveTaskMap(plain)

    p_cursor = i_cursor = 0
    p_end = i_end = 0

    # First turn selects first 32 keys (10..320), freezing cycle_end = 640.
    p_sel = _reference_select(plain, cursor=p_cursor, cycle_end=p_end, detect_more=True)
    i_sel = select_active_task_page(indexed, cursor=i_cursor, cycle_end=i_end, detect_more=True)
    assert i_sel == p_sel
    p_cursor = p_sel.task_ids[-1]
    p_end = p_sel.cycle_end
    i_cursor = i_sel.task_ids[-1]
    i_end = i_sel.cycle_end

    if mutation == "insert_beyond_cycle_end":
        for store in (plain, indexed):
            store[9990] = "raysubmit_9990"
    elif mutation == "insert_behind_cursor":
        for store in (plain, indexed):
            store[5] = "raysubmit_5"
    elif mutation == "insert_inside_remaining_window":
        for store in (plain, indexed):
            store[325] = "raysubmit_325"
    elif mutation == "delete_unseen_tail_key":
        for store in (plain, indexed):
            del store[400]
    elif mutation == "delete_high_water_and_remaining_tail":
        for key in range(330, 650, 10):
            del plain[key]
            del indexed[key]

    _assert_index_invariants(indexed)

    # Run 3 subsequent turns (remaining cycle + wrap + next page) and verify exact parity.
    for _ in range(3):
        p_sel = _reference_select(plain, cursor=p_cursor, cycle_end=p_end, detect_more=True)
        i_sel = select_active_task_page(indexed, cursor=i_cursor, cycle_end=i_end, detect_more=True)
        assert i_sel == p_sel
        if p_sel.wrapped:
            p_cursor, p_end = 0, p_sel.cycle_end
            i_cursor, i_end = 0, i_sel.cycle_end
        if p_sel.task_ids:
            p_cursor = p_sel.task_ids[-1]
            i_cursor = i_sel.task_ids[-1]


def test_selector_comparisons_scale_logarithmically_per_page_not_quadratically() -> None:
    """Measure exact key comparisons through Command's real selector paths."""
    indexed_totals: dict[int, int] = {}
    reference_totals: dict[int, int] = {}

    for population in (64, 256, 1024):
        pages = population // MAINTENANCE_PAGE_SIZE

        # 1. Indexed Command._active_reconciliation_page() sweep.
        cmd = Command(stdout=StringIO())
        idx_counter = _ComparisonCounter()
        idx_keys = [_CountedKey(i + 1, idx_counter) for i in range(population)]
        cmd.active_tasks = {key: f"raysubmit_{int(key)}" for key in idx_keys}
        idx_counter.count = 0  # measure selector comparisons only, not setup sorting
        visited_indexed: list[int] = []
        for _ in range(pages):
            page = cmd._active_reconciliation_page()
            visited_indexed.extend(int(pk) for pk in page)
            cmd._active_reconciliation_cursor = page[-1]
        assert visited_indexed == list(range(1, population + 1))
        indexed_totals[population] = idx_counter.count

        # 2. Plain-dict nsmallest reference sweep (pre-change quadratic baseline).
        ref_counter = _ComparisonCounter()
        ref_keys = [_CountedKey(i + 1, ref_counter) for i in range(population)]
        plain_map = {key: f"raysubmit_{int(key)}" for key in ref_keys}
        ref_counter.count = 0
        cursor: int = 0
        cycle_end: int = 0
        visited_ref: list[int] = []
        for _ in range(pages):
            sel = _reference_select(plain_map, cursor=cursor, cycle_end=cycle_end, detect_more=True)
            if sel.wrapped:
                cursor = 0
                cycle_end = sel.cycle_end
            visited_ref.extend(int(pk) for pk in sel.task_ids)
            cursor = sel.task_ids[-1]
        assert visited_ref == list(range(1, population + 1))
        reference_totals[population] = ref_counter.count

    # At N=1024, quadratic reference exceeds 30,000 comparisons while indexed stays O((N/32) log N).
    assert reference_totals[1024] > 30_000
    assert indexed_totals[1024] < 1_000
    assert reference_totals[1024] // max(1, indexed_totals[1024]) >= 30

    # Doubling/quadrupling N grows indexed sweep comparisons nearly linearly (not 16x).
    assert indexed_totals[1024] < indexed_totals[256] * 6


def test_indexed_active_task_map_auxiliary_memory_is_bounded_and_releases_on_drain() -> None:
    population = 1024
    mapping = IndexedActiveTaskMap({i: f"raysubmit_{i}" for i in range(1, population + 1)})
    aux_bytes = (
        sys.getsizeof(mapping._blocks)
        + sys.getsizeof(mapping._block_maxes)
        + sum(sys.getsizeof(block) for block in mapping._blocks)
    )
    # Chunked pointer lists stay under 16 bytes per active task (no integer copies).
    assert aux_bytes < population * 16

    for key in range(1, population + 1):
        mapping.pop(key)
    assert mapping._blocks == []
    assert mapping._block_maxes == []


def test_command_active_tasks_property_wraps_plain_dicts_and_preserves_indexed() -> None:
    cmd = Command(stdout=StringIO())
    assert isinstance(cmd.active_tasks, IndexedActiveTaskMap)

    cmd.active_tasks = {3: "job-3", 1: "job-1", 2: "job-2"}
    assert isinstance(cmd.active_tasks, IndexedActiveTaskMap)
    assert cmd.active_tasks == {1: "job-1", 2: "job-2", 3: "job-3"}
    _assert_index_invariants(cmd.active_tasks)

    existing = IndexedActiveTaskMap({9: "job-9"})
    cmd.active_tasks = existing
    assert cmd.active_tasks is existing


@pytest.mark.django_db
def test_reconcile_and_completion_polling_share_indexed_map_with_independent_cursors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cmd = Command(stdout=StringIO())
    cmd.worker_id = "indexed-selector-worker"
    tasks = RayTaskExecution.objects.bulk_create(
        [
            RayTaskExecution(
                task_id=f"indexed-selector-{index}",
                callable_path="testproject.tasks.add_numbers",
                state=TaskState.RUNNING,
                claimed_by_worker=cmd.worker_id,
                ray_job_id=f"raysubmit_indexed_{index}",
                attempt_number=1,
                execution_generation=0,
                completion_data="receipt" if index >= 64 else None,
            )
            for index in range(80)
        ]
    )
    cmd.active_tasks = {task.pk: str(task.ray_job_id) for task in reversed(tasks)}
    cmd.active_task_identities = {task.pk: (1, 0) for task in tasks}
    monkeypatch.setattr(cmd, "_authoritative_protocol_range_for_scan", lambda: PROTOCOLS)
    monkeypatch.setattr("django_ray.runner.ray_job.RayJobRunner", Mock())

    reconciled: list[int] = []
    polled: list[int] = []

    def fake_reconcile(task: RayTaskExecution, runner: object, **kwargs: object) -> None:
        if kwargs.get("completion_only"):
            polled.append(task.pk)
        else:
            reconciled.append(task.pk)

    monkeypatch.setattr(cmd, "_reconcile_ray_job_task", fake_reconcile)

    # Interleave reconciliation turns and completion-poll turns; cursors stay independent.
    cmd.reconcile_tasks()
    assert len(reconciled) == 32
    assert cmd._active_reconciliation_pending is True

    cmd.poll_ray_job_completions()  # tasks[0..31] -> 0 receipts
    assert polled == []
    cmd.poll_ray_job_completions()  # tasks[32..63] -> 0 receipts
    assert polled == []
    cmd.poll_ray_job_completions()  # tasks[64..79] -> 16 receipts
    assert len(polled) == 16
    assert set(polled) == {task.pk for task in tasks[64:]}

    # Reconciliation finishes its remaining 48 tasks across 2 more turns without skipping any.
    cmd.reconcile_tasks()
    assert len(reconciled) == 64
    assert cmd._active_reconciliation_pending is True
    cmd.reconcile_tasks()
    assert reconciled == [task.pk for task in tasks]
    assert cmd._active_reconciliation_pending is False

    # Plain-dict SimpleNamespace fallback remains compatible for unit doubles.
    fake = SimpleNamespace(
        active_tasks={task.pk: str(task.ray_job_id) for task in tasks[:40]},
        _active_reconciliation_cursor=0,
        _active_reconciliation_cycle_end=0,
        _active_reconciliation_pending=False,
    )
    from django_ray.worker.reconciler import active_reconciliation_page

    first_page = active_reconciliation_page(fake)
    assert first_page == [task.pk for task in tasks[:32]]
    assert fake._active_reconciliation_pending is True
