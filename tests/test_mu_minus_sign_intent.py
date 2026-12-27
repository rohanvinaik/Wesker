"""The μ⁻ sign is minted at Wesker, once, and carried up, not re-derived from ``dimension``.

Defect: a μ⁻ mutant carried its sub-mode only inside ``dimension`` (``OUTPUT:<mode>:<line>``), and its catalog
operator (``none``, ``const``, ``id``, ...) on no field at all. A layer above recovered the mode by splitting
``dimension``, and ``dimension`` is ``""`` under ``greedy=False``, so the sign vanished there. Task W of slice 1
adds ``operator`` and ``mode`` to ``Mutant``, a ``polarity`` property, and carries the three onto the survivor
record. These pins are written from ``Uroboros/docs/slices/01-sign.md`` (Task W) and ``Wesker/docs/CODE_MAP.md``
§E and §F3, not from the old ``dimension`` parse.
"""

from __future__ import annotations

import ast
from dataclasses import replace

import pytest

from Wesker.engine import (
    MutationCategory,
    generate_mutants,
    isolated_mutant_node,
    run_function_profiling,
)
from Wesker.mu_minus import MU_MINUS_CATALOG, operator_of

# Every OUTPUT sub-mode the catalog names, read off its row. The two mixed-status modes resolve to their built
# row: return_const is const (built), not 0 (realized_by); return_drop is drop (built), not dict (partial).
_KEY_OF_BARE_MODE = {
    "return_none": "none",
    "return_const": "const",
    "return_identity": "id",
    "return_zero_of": "zero-of",
    "return_type": "type",
    "return_stale": "stale",
    "return_not": "not",
    "return_true": "true",
    "return_false": "false",
    "return_negate": "neg",
    "return_abs": "abs",
    "return_plus_one": "±1",
    "return_minus_one": "±1",
    "return_next_up": "±ε",
    "return_next_down": "±ε",
    "return_scale": "scale",
    "return_round": "round",
    "return_nan": "NaN",
    "return_inf": "inf",
    "return_empty": "empty",
    "return_truncate": "trunc",
    "return_swapcase": "case",
    "return_pad": "ws",
    "return_reverse": "rev",
    "return_reorder": "perm",
    "return_drop": "drop",
    "return_duplicate": "dup",
    "return_singleton": "singleton",
    "return_ctype": "ctype",
    "return_field_default": "dict",
    "return_adjacent": "adj",
    "return_sortbreak": "sortbreak",
    "yield_truncate": "yield",
    "yield_drop_first": "yield",
    "yield_duplicate_last": "yield",
    "yield_empty": "yield",
    "raise_swallow": "raise",
}
# The state-noop row's two modes are not OUTPUT modes; they are given as they are in the catalog.
_KEY_OF_OTHER_MODE = {"STATE:remove_assign": "state-noop", "STMT": "state-noop"}

_SRC = "def f(x):\n    return x * 2\n"


@pytest.mark.parametrize(("mode", "key"), sorted(_KEY_OF_BARE_MODE.items()))
def test_bare_mode_resolves_to_its_catalog_key(mode, key):
    assert operator_of(mode) == key


@pytest.mark.parametrize(("mode", "key"), sorted(_KEY_OF_BARE_MODE.items()))
def test_qualified_mode_resolves_to_the_same_key(mode, key):
    assert operator_of(f"OUTPUT:{mode}") == key


@pytest.mark.parametrize(("mode", "key"), sorted(_KEY_OF_OTHER_MODE.items()))
def test_non_output_catalog_mode_is_given_as_it_is(mode, key):
    assert operator_of(mode) == key


def test_the_table_names_every_catalog_mode_and_nothing_else():
    catalog_modes = {m for op in MU_MINUS_CATALOG for m in op.modes}
    named = {f"OUTPUT:{m}" for m in _KEY_OF_BARE_MODE} | set(_KEY_OF_OTHER_MODE)
    assert catalog_modes == named


def test_built_row_wins_over_realized_by_and_partial():
    assert operator_of("return_const") == "const"
    assert operator_of("OUTPUT:return_drop") == "drop"


@pytest.mark.parametrize("mode", ["no_such_mode", "", "OUTPUT:no_such_mode", "OUTPUT:"])
def test_a_string_no_row_contains_is_empty(mode):
    assert operator_of(mode) == ""


def test_every_mu_minus_mutant_carries_operator_mode_and_negative_polarity():
    node = ast.parse(_SRC).body[0]
    muts = generate_mutants(
        node,
        {MutationCategory.OUTPUT},
        max_per_category=0,
        observed_return_types=frozenset({"int"}),
    )
    pairs = {(m.mode, m.operator) for m in muts}
    assert {
        ("return_none", "none"),
        ("return_const", "const"),
        ("return_identity", "id"),
        ("return_stale", "stale"),
    } <= pairs
    for m in muts:
        assert m.polarity == "negative"
        assert m.operator == _KEY_OF_BARE_MODE[m.mode]


def test_greedy_false_mu_minus_mutants_still_carry_the_sign():
    node = ast.parse(_SRC).body[0]
    muts = generate_mutants(
        node,
        {MutationCategory.OUTPUT},
        max_per_category=0,
        greedy=False,
        observed_return_types=frozenset({"int"}),
    )
    assert any(m.dimension == "" for m in muts), (
        "greedy=False must leave dimension empty"
    )
    for m in muts:
        assert m.polarity == "negative"
        assert m.mode in _KEY_OF_BARE_MODE
        assert m.operator == _KEY_OF_BARE_MODE[m.mode]


def test_mu_plus_mutant_is_positive_with_no_operator_or_mode():
    node = ast.parse(_SRC).body[0]
    muts = generate_mutants(node, {MutationCategory.ARITHMETIC}, max_per_category=0)
    assert muts
    for m in muts:
        assert (m.polarity, m.operator, m.mode) == ("positive", "", "")


def test_isolated_node_branches_on_the_mode_field_not_dimension():
    gen = ast.parse("def g(n):\n    for i in range(n):\n        yield i\n").body[0]
    muts = generate_mutants(gen, {MutationCategory.OUTPUT}, max_per_category=0)
    wrapper = next(
        m for m in muts if m.wrapper_factory is not None and m.mode == "yield_truncate"
    )
    assert isinstance(isolated_mutant_node(wrapper), ast.FunctionDef)
    assert isinstance(
        isolated_mutant_node(replace(wrapper, dimension="")), ast.FunctionDef
    )
    no_mode = replace(wrapper, mode="")
    assert isolated_mutant_node(no_mode) is no_mode.mutated_node


_E2E_SRC = "def f(x):\n    return x * 2\n\ndef test_runs():\n    f(3)\n"


def _profile_output_survivors():
    ns: dict = {}
    exec(_E2E_SRC, ns)  # noqa: S102
    node = ast.parse(_E2E_SRC).body[0]
    return run_function_profiling(
        node, "m::f", {MutationCategory.OUTPUT}, [ns["test_runs"]], ns["f"]
    )


def test_survivor_records_carry_the_sign_of_their_mutant():
    pr = _profile_output_survivors()
    records = [r for r in pr.survivor_records if r["category"] == "OUTPUT"]
    assert records, "an unpinned return must leave mu-minus survivors"
    for r in records:
        assert r["polarity"] == "negative"
        assert r["mode"] in _KEY_OF_BARE_MODE
        assert r["operator"] == _KEY_OF_BARE_MODE[r["mode"]]


def test_crash_kill_survivor_keeps_the_sign_it_was_given():
    pr = _profile_output_survivors()
    pr.killed_records.append(
        {
            "mutant_id": "crash-1",
            "mutant": "crash",
            "category": "OUTPUT",
            "mutated_line": 1,
            "dimension": "OUTPUT:return_none:1",
            "change": "",
            "diff_summary": "",
            "killed_by": "crash",
            "elapsed_ms": 0.0,
            "polarity": "negative",
            "operator": "none",
            "mode": "return_none",
        }
    )
    (crash,) = [r for r in pr.value_survivor_records if r["mutant_id"] == "crash-1"]
    assert (crash["polarity"], crash["operator"], crash["mode"]) == (
        "negative",
        "none",
        "return_none",
    )
