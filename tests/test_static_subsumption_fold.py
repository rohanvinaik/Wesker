"""The obligation universe drops the statically subsumed mutants, and every run form carries the set.

Four things are pinned here. The count drop: ``distinct_obligations`` removes exactly the subsumed
obligations, killed or surviving, and never goes negative (W4, hand-tested because its signature is
not a convergeable pin). The id bridge: the property re-keys the description-keyed kill matrix by
mutant id through the killed records. The shard and converged run forms carry the same static set
(K2, K3). The sign: a statically subsumed mu-minus mutant stays in ``survivor_records``, which is
unchanged, and is absent from the negative obligation set (W3, K4).
"""

from __future__ import annotations

import ast
import dataclasses
from pathlib import Path

from Wesker.engine import (
    MutationCategory,
    ProfilingResult,
    generate_mutants,
    run_function_converged,
    run_function_profiling,
)
from Wesker.subsumption import distinct_obligations


def _dead_tail_target(x):
    return x
    return 0


def _test_dead_tail_returns_x():
    assert _dead_tail_target(3) == 3


def _except_base_target(x):
    try:
        return x
    except BaseException:  # noqa: BLE001 (the handler the no-op widen mutant reproduces)
        return 0


def _test_except_base_returns_x():
    assert _except_base_target(3) == 3


_KEY = f"{__file__}::_dead_tail_target"
_CATEGORIES = {MutationCategory.OUTPUT, MutationCategory.VALUE, MutationCategory.STMT}


def _target_node() -> ast.FunctionDef:
    tree = ast.parse(Path(__file__).read_text())
    return next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_dead_tail_target"
    )


def _negative_obligations(result: ProfilingResult) -> set[str]:
    """The negative (mu-minus) obligation set: the negative survivors less the statically subsumed."""
    negative = {
        r["mutant_id"] for r in result.survivor_records if r["polarity"] == "negative"
    }
    return negative - set(result.static_subsumed)


def test_distinct_obligations_drops_exactly_the_subsumed_obligations():
    """W4, the count drop. A killed subsumed mutant (S) is its own group, and a subsumed survivor (s1)
    is not an obligation. Without the subsumed set the count is 3 groups plus 3 survivors, which is 6.
    With it the count is 2 plus 2, which is 4, so the drop is exactly the two subsumed obligations."""
    kill_matrix = {"A": ["t1"], "B": ["t1"], "C": ["t2"], "S": ["t3"]}
    survivors = {"s1", "s2", "s3"}
    assert distinct_obligations(kill_matrix, survivors, set()) == 6
    assert distinct_obligations(kill_matrix, survivors, {"S", "s1"}) == 4


def test_a_subsumed_mutant_no_test_reached_cannot_drive_the_count_negative():
    """Set difference, not subtraction. A subsumed mutant that no test entered is in neither the kill
    matrix nor the survivors, so the count is unchanged rather than dropping below zero."""
    assert distinct_obligations({}, set(), {"U"}) == 0
    assert distinct_obligations({"A": ["t1"]}, {"s1"}, {"U"}) == 2


def test_the_property_drops_subsumed_mutants_by_id_through_the_killed_records():
    """The kill matrix is keyed by description, so the property re-keys it by mutant id through the
    killed records. A subsumed killed mutant leaves its group, and a subsumed survivor leaves the
    count."""
    result = ProfilingResult(
        total_mutants=4,
        total_killed=3,
        total_survived=1,
        kill_matrix={"M1: a": ["t1"], "M2: b": ["t1"], "M3: c": ["t2"]},
        killed_records=[
            {"mutant_id": "M1", "mutant": "M1: a"},
            {"mutant_id": "M2", "mutant": "M2: b"},
            {"mutant_id": "M3", "mutant": "M3: c"},
        ],
        survivor_records=[{"mutant_id": "S1", "mutant": "S1: d"}],
    )
    # Groups [M1, M2] and [M3], plus the survivor S1.
    assert result.distinct_obligations == 3
    result.static_subsumed = {"M3": "dead_region", "S1": "dead_region"}
    # M3 leaves its own group and S1 leaves the count; M1 and M2 remain one group.
    assert result.distinct_obligations == 1
    assert result.to_dict()["static_subsumed"] == {
        "M3": "dead_region",
        "S1": "dead_region",
    }


def test_a_subsumed_mu_minus_mutant_stays_in_the_records_but_not_in_the_negative_obligations():
    """W3 and K4. The dead return's mu-minus mutants are statically subsumed. survivor_records is
    unchanged (R6), so they are still listed there. They are absent from the negative obligation set,
    which is the negative survivors less the statically subsumed."""
    node = _target_node()
    dead_line = node.body[1].lineno
    result = run_function_profiling(
        node, _KEY, _CATEGORIES, [_test_dead_tail_returns_x], _dead_tail_target
    )
    dead = [
        r["mutant_id"]
        for r in result.survivor_records
        if r["polarity"] == "negative" and r["mutated_line"] == dead_line
    ]
    assert dead, "the dead return must yield a negative survivor to confirm against"
    assert all(mid in result.static_subsumed for mid in dead)
    assert set(dead) <= {r["mutant_id"] for r in result.survivor_records}
    assert not set(dead) & _negative_obligations(result)
    assert result.to_dict()["static_subsumed"] == dict(result.static_subsumed)


def test_every_shard_of_one_run_carries_the_same_static_set():
    """K2. The static set is decided over the full generated list before the shard slice, so a shard
    that evaluates one mutant still carries the whole set."""
    node = _target_node()
    full = run_function_profiling(
        node, _KEY, _CATEGORIES, [_test_dead_tail_returns_x], _dead_tail_target
    )
    shard = run_function_profiling(
        node,
        _KEY,
        _CATEGORIES,
        [_test_dead_tail_returns_x],
        _dead_tail_target,
        mutant_slice=(0, 1),
    )
    assert full.static_subsumed
    assert shard.static_subsumed == full.static_subsumed


def test_the_converged_run_form_carries_the_same_static_set_as_profiling():
    """K3. The converged path takes the static set over the unique mutants it generates, so with the
    same generation limit it carries the same set as the profiling path."""
    node = _target_node()
    profiled = run_function_profiling(
        node, _KEY, _CATEGORIES, [_test_dead_tail_returns_x], _dead_tail_target
    )
    converged = run_function_converged(
        node,
        _KEY,
        _CATEGORIES,
        [_test_dead_tail_returns_x],
        _dead_tail_target,
        max_per_category=0,
    )
    assert profiled.static_subsumed
    assert converged.static_subsumed == profiled.static_subsumed


def test_the_no_op_mutant_is_excluded_from_the_obligation_universe_and_does_not_stop_the_run():
    """K7. A widen mutant on a handler that already catches BaseException is the original. It is
    subsumed as identical_to_original, and it does not stop the run. It survives, since the test passes
    on the original, so it is counted among the survivors until the obligation universe excludes it:
    the count is lower by exactly that one than with the subsumed set cleared."""
    node = _named_target_node("_except_base_target")
    result = run_function_profiling(
        node,
        f"{__file__}::_except_base_target",
        {MutationCategory.EXCEPTION},
        [_test_except_base_returns_x],
        _except_base_target,
    )
    no_op_ids = {
        m.mutant_id
        for m in generate_mutants(
            node, {MutationCategory.EXCEPTION}, max_per_category=0, greedy=False
        )
        if m.wrapper_factory is None and ast.dump(m.mutated_node) == ast.dump(node)
    }
    assert no_op_ids
    assert all(
        result.static_subsumed.get(mid) == "identical_to_original" for mid in no_op_ids
    )
    survivor_ids = {r["mutant_id"] for r in result.survivor_records}
    assert no_op_ids <= survivor_ids
    cleared = dataclasses.replace(result, static_subsumed={})
    assert cleared.distinct_obligations - result.distinct_obligations == len(no_op_ids)


def _named_target_node(name: str) -> ast.FunctionDef:
    tree = ast.parse(Path(__file__).read_text())
    return next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )
