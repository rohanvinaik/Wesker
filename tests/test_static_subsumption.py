"""Static subsumption marks only what the AST proves creates no independent distinction.

This is slice 3, Task W. Each structural kind pins a subsumed mutant with its reason. The over-pruning
guard pins a genuine mutation at a reachable site as NOT subsumed. A Form-B wrapper marker has no AST
site, so it is never subsumed. The pure decision over the four booleans is pinned by its converged
suite (tests/detective/test_Wesker_subsumption_subsumption_reason_*_synth.py).
"""

from __future__ import annotations

import ast
import copy

import pytest

from Wesker.engine import Mutant, MutationCategory, generate_mutants
from Wesker.subsumption import _changed_sites, static_subsumption


def _function_and_mutants(source: str):
    fn = ast.parse(source).body[0]
    mutants = generate_mutants(
        fn, set(MutationCategory), max_per_category=0, greedy=False
    )
    return fn, mutants


def _on_lines(mutants, lines):
    return [m for m in mutants if m.mutated_line in lines]


def _changed_span(original: str, mutated: str) -> tuple[int, int]:
    """The smallest span of the original text that differs from the mutated text."""
    limit = min(len(original), len(mutated))
    prefix = 0
    while prefix < limit and original[prefix] == mutated[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and original[-1 - suffix] == mutated[-1 - suffix]:
        suffix += 1
    return prefix, len(original) - suffix


def _assert_marks_exactly_the_operand(marked, mutants, original, line, lo, hi):
    """Every mutant changing text inside [lo, hi) of the given line is marked as short-circuited,
    and no other mutant on that line is marked."""
    on_line = _on_lines(mutants, {line})
    assert on_line
    for mutant in on_line:
        start, end = _changed_span(original, ast.unparse(mutant.mutated_node))
        if lo <= start and end <= hi:
            assert marked.get(mutant.mutant_id) == "short_circuit_operand", (
                mutant.mutant_id
            )
        else:
            assert mutant.mutant_id not in marked, mutant.mutant_id
    assert any(marked.get(m.mutant_id) == "short_circuit_operand" for m in on_line)


@pytest.mark.parametrize("test", ["False", "0"])
def test_the_body_of_an_if_with_a_false_literal_is_a_dead_region(test):
    """Kind 2: the body of `if False:` (or `if 0:`) never runs, so a mutation inside it creates no
    distinction. The test itself stays live: mutating the literal would make the body run."""
    fn, mutants = _function_and_mutants(
        f"def f(x):\n    if {test}:\n        y = x + 1\n    return x\n"
    )
    marked = static_subsumption(fn, mutants)
    body = _on_lines(mutants, {3})
    assert body
    assert all(marked.get(m.mutant_id) == "dead_region" for m in body)
    assert not [m for m in _on_lines(mutants, {2, 4}) if m.mutant_id in marked]


def test_the_body_of_a_while_with_a_false_literal_is_a_dead_region():
    """Kind 2: `while False:` never enters its body."""
    fn, mutants = _function_and_mutants(
        "def f(x):\n    while False:\n        x = x + 1\n    return x\n"
    )
    marked = static_subsumption(fn, mutants)
    body = _on_lines(mutants, {3})
    assert body
    assert all(marked.get(m.mutant_id) == "dead_region" for m in body)
    assert not [m for m in _on_lines(mutants, {2, 4}) if m.mutant_id in marked]


@pytest.mark.parametrize("jump", ["return x", "raise ValueError(x)"])
def test_code_after_an_unconditional_return_or_raise_is_a_dead_region(jump):
    """Kind 2: a statement after an unconditional jump in the same block is unreachable, and so is
    deleting it. The jump itself is live."""
    fn, mutants = _function_and_mutants(f"def f(x):\n    {jump}\n    y = x + 1\n")
    marked = static_subsumption(fn, mutants)
    tail = _on_lines(mutants, {3})
    assert tail
    assert all(marked.get(m.mutant_id) == "dead_region" for m in tail)
    assert not [m for m in _on_lines(mutants, {2}) if m.mutant_id in marked]


@pytest.mark.parametrize("jump", ["break", "continue"])
def test_code_after_break_or_continue_in_a_loop_is_a_dead_region(jump):
    """Kind 2: the same rule for the loop jumps, read within the loop body."""
    fn, mutants = _function_and_mutants(
        f"def f(xs):\n    for x in xs:\n        {jump}\n        y = x + 1\n    return xs\n"
    )
    marked = static_subsumption(fn, mutants)
    tail = _on_lines(mutants, {4})
    assert tail
    assert all(marked.get(m.mutant_id) == "dead_region" for m in tail)
    assert not [m for m in _on_lines(mutants, {3, 5}) if m.mutant_id in marked]


@pytest.mark.parametrize(("operator", "constant"), [("and", "False"), ("or", "True")])
def test_the_right_operand_under_a_short_circuiting_literal_is_short_circuited(
    operator, constant
):
    """Kind 1: `False and E` never evaluates E, and `True or E` never evaluates E. A mutation
    inside E is subsumed. A mutation of the literal, or of the connective, changes whether E runs,
    so it stays an obligation."""
    source = f"def f(x):\n    return {constant} {operator} x + 1\n"
    fn, mutants = _function_and_mutants(source)
    marked = static_subsumption(fn, mutants)
    original = ast.unparse(fn)
    operand_lo = original.index(f" {operator} ") + len(f" {operator} ")
    _assert_marks_exactly_the_operand(
        marked, mutants, original, 2, operand_lo, len(original)
    )


def test_the_untaken_arm_of_a_ternary_under_a_true_literal_is_short_circuited():
    """Kind 1: under `if True` the else arm is never taken."""
    fn, mutants = _function_and_mutants("def f(x):\n    return x if True else x + 1\n")
    marked = static_subsumption(fn, mutants)
    original = ast.unparse(fn)
    orelse_lo = original.index(" else ") + len(" else ")
    _assert_marks_exactly_the_operand(
        marked, mutants, original, 2, orelse_lo, len(original)
    )


def test_the_untaken_arm_of_a_ternary_under_a_false_literal_is_short_circuited():
    """Kind 1: under `if False` the body arm is never taken. A whole-return perturbation replaces
    the arm together with the live arm, so it is a distinction and is not marked."""
    fn, mutants = _function_and_mutants("def f(x):\n    return x + 1 if False else x\n")
    marked = static_subsumption(fn, mutants)
    original = ast.unparse(fn)
    body_lo = original.index("return ") + len("return ")
    body_hi = original.index(" if ")
    _assert_marks_exactly_the_operand(marked, mutants, original, 2, body_lo, body_hi)


def test_the_else_branch_of_an_if_with_a_true_literal_is_a_dead_region():
    """The untaken else of `if True:` is dead, in the same way as the body of `if False:`."""
    fn, mutants = _function_and_mutants(
        "def f(x):\n    if True:\n        return x\n    else:\n        return x + 1\n"
    )
    marked = static_subsumption(fn, mutants)
    dead = _on_lines(mutants, {5})
    assert dead
    assert all(marked.get(m.mutant_id) == "dead_region" for m in dead)
    assert not [m for m in _on_lines(mutants, {2, 3}) if m.mutant_id in marked]


def test_the_else_of_a_while_with_a_true_literal_is_a_dead_region():
    """The else of `while True:` runs only when the test becomes false, and it never does, so it is
    dead. The loop body stays live."""
    fn, mutants = _function_and_mutants(
        "def f(x):\n    while True:\n        x = x + 1\n    else:\n        x = 0\n    return x\n"
    )
    marked = static_subsumption(fn, mutants)
    dead = _on_lines(mutants, {5})
    assert dead
    assert all(marked.get(m.mutant_id) == "dead_region" for m in dead)
    assert not [m for m in _on_lines(mutants, {3, 6}) if m.mutant_id in marked]


def test_every_operand_after_the_first_short_circuiting_literal_is_short_circuited():
    """Kind 1, F3: in `a and False and c`, the `False` operand is evaluated when `a` is true, but `c`
    never is, whatever `a` is. Every operand after the first short-circuiting literal is subsumed. The
    operands before it, and the literal itself, stay obligations."""
    fn, mutants = _function_and_mutants(
        "def f(a, c):\n    return a and False and c + 1\n"
    )
    marked = static_subsumption(fn, mutants)
    original = ast.unparse(fn)
    _assert_marks_exactly_the_operand(
        marked, mutants, original, 2, original.index("c + 1"), len(original)
    )


def test_a_branch_forced_false_by_a_leading_literal_makes_its_body_dead():
    """F4: `False and x` is always false, so the body of `if False and x:` never runs."""
    fn, mutants = _function_and_mutants(
        "def f(x):\n    if False and x:\n        y = x + 1\n    return x\n"
    )
    marked = static_subsumption(fn, mutants)
    body = _on_lines(mutants, {3})
    assert body
    assert all(marked.get(m.mutant_id) == "dead_region" for m in body)


def test_a_branch_forced_true_by_a_leading_literal_makes_its_else_dead():
    """F4: `True or x` is always true, so the else of `if True or x:` never runs."""
    fn, mutants = _function_and_mutants(
        "def f(x):\n    if True or x:\n        return x\n    else:\n        return x + 1\n"
    )
    marked = static_subsumption(fn, mutants)
    dead = _on_lines(mutants, {5})
    assert dead
    assert all(marked.get(m.mutant_id) == "dead_region" for m in dead)
    assert not [m for m in _on_lines(mutants, {3}) if m.mutant_id in marked]


@pytest.mark.parametrize("test", ["x and False", "False or x"])
def test_a_test_not_forced_by_a_leading_literal_keeps_its_body_live(test):
    """F4's guard: constancy after the leading operand is not looked for, and a literal that does not
    short-circuit the operation settles nothing. `x and False` and `False or x` keep their bodies
    live."""
    fn, mutants = _function_and_mutants(
        f"def f(x):\n    if {test}:\n        y = x + 1\n    return x\n"
    )
    marked = static_subsumption(fn, mutants)
    assert not [m for m in _on_lines(mutants, {3}) if m.mutant_id in marked]


def test_a_repeated_distinction_is_dominated_within_one_polarity_only():
    """Kind 3: two positive mutants that change the function to the same code make one distinction, so
    the lexicographically-first id is kept and the other is dominated. A negative mutant with the same
    code is a different obligation, so it is not grouped with them."""
    fn, mutants = _function_and_mutants("def f(x):\n    return x + 1\n")
    positive = next(m for m in mutants if m.polarity == "positive")
    digest = positive.mutant_id.partition("_")[2]
    twin = Mutant(
        category=MutationCategory.TYPE,
        original_node=fn,
        mutated_node=positive.mutated_node,
        description="TYPE twin",
        mutant_id=f"TYPE_{digest}",
    )
    negative_twin = Mutant(
        category=MutationCategory.OUTPUT,
        original_node=fn,
        mutated_node=positive.mutated_node,
        description="OUTPUT twin",
        mutant_id=f"OUTPUT_{digest}",
    )
    marked = static_subsumption(fn, [*mutants, twin, negative_twin])
    kept, repeated = sorted([positive.mutant_id, twin.mutant_id])
    assert marked == {repeated: "same_site_dominated"}
    assert kept not in marked
    assert negative_twin.mutant_id not in marked


def test_genuine_mutations_at_reachable_sites_are_never_subsumed():
    """The over-pruning guard. No literal guards any of these operands, and no statement is dead, so
    every mutant is a real distinction and none may be marked."""
    fn, mutants = _function_and_mutants(
        "def f(x, y):\n"
        "    if x:\n"
        "        return x + y\n"
        "    z = x if y else x - y\n"
        "    return z and y\n"
    )
    assert mutants
    assert static_subsumption(fn, mutants) == {}


def test_a_form_b_wrapper_marker_is_never_subsumed():
    """No AST site means subsumption cannot be proven, so the wrapper stays an obligation even in a
    function that does have a dead region. The statement after `return` is still marked."""
    fn, mutants = _function_and_mutants(
        "def h(n):\n    yield n\n    return None\n    x = 1\n"
    )
    wrappers = [m for m in mutants if m.wrapper_factory is not None]
    assert wrappers
    marked = static_subsumption(fn, mutants)
    assert not [m for m in wrappers if m.mutant_id in marked]
    assert any(
        marked.get(m.mutant_id) == "dead_region" for m in _on_lines(mutants, {4})
    )


def test_a_constant_that_changes_only_its_type_is_a_real_change_not_a_zero_change():
    """A `return True` changed to `return 1` is equal in Python, but it is a different constant in the
    tree. It is a real change at a live site: it is not subsumed, and it does not stop the run."""
    fn = ast.parse("def f(x):\n    return True\n").body[0]
    mutated = copy.deepcopy(fn)
    mutated.body[0].value.value = 1
    mutant = Mutant(
        category=MutationCategory.OUTPUT,
        original_node=fn,
        mutated_node=mutated,
        description="OUTPUT_typeonly: return 1",
        mutant_id="OUTPUT_typeonly",
    )
    assert _changed_sites(fn, mutated) == [("node", fn.body[0].value)]
    assert static_subsumption(fn, [mutant]) == {}


def test_a_mutant_identical_to_the_original_is_subsumed_and_does_not_raise():
    """A mutant whose tree is the original's changes no node. It is the original, so it creates no
    distinction at all: it is subsumed as identical_to_original, decided in the shell, and nothing
    raises."""
    fn = ast.parse("def f(x):\n    return x\n").body[0]
    mutant = Mutant(
        category=MutationCategory.VALUE,
        original_node=fn,
        mutated_node=copy.deepcopy(fn),
        description="VALUE_unchanged: no change",
        mutant_id="VALUE_unchanged",
    )
    assert static_subsumption(fn, [mutant]) == {
        "VALUE_unchanged": "identical_to_original"
    }


_EXCEPT_BASE_SOURCE = (
    "def guarded(x):\n"
    "    try:\n"
    "        return x\n"
    "    except BaseException:\n"
    "        return 0\n"
)


def test_the_no_op_widen_of_a_base_exception_handler_is_identical_to_original_and_does_not_raise():
    """The widen mode on a handler that already catches BaseException, the widest type, yields a tree
    identical to the original. That mutant is subsumed as identical_to_original, and it does not stop
    the run. No other mutant of this function is marked."""
    fn, mutants = _function_and_mutants(_EXCEPT_BASE_SOURCE)
    no_op_ids = {
        m.mutant_id
        for m in mutants
        if m.wrapper_factory is None and ast.dump(m.mutated_node) == ast.dump(fn)
    }
    assert no_op_ids, (
        "the widen of BaseException must yield an identical mutant to check"
    )
    marked = static_subsumption(fn, mutants)
    assert all(marked[mutant_id] == "identical_to_original" for mutant_id in no_op_ids)
    assert not [
        m for m in mutants if m.mutant_id not in no_op_ids and m.mutant_id in marked
    ]
