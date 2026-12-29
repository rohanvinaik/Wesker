"""Empirical mutant redundancy — manage cost by duplication, not by sampling (issue #25).

Cost is managed today by QUANTITY: `--max-per-category`, pass indices, sampling. Every one of
those reduces cost by reducing coverage of the universe, which weakens the completeness claim
in exchange. The literature manages it by REDUNDANCY instead, which is the principled version
of the same lever and costs the claim nothing: a mutant whose kill is implied by another's
contributes no discriminating power, so dropping it from a REPORT removes a duplicate rather
than an obligation.

> Citation recalled, not looked up (Ammann, Delamaro & Offutt on minimal mutant sets). Verify
> before quoting publicly.

WHAT THIS IS FOR, AND THE ONE THING IT MUST NEVER DO. A user staring at 40 survivors is mostly
staring at 40 spellings of a handful of distinctions. Grouping them turns "40 unpinned
behaviours" into the honest, actionable number. But the grouping is derived from the CURRENT
suite's kill matrix, so it is an empirical fact about that suite and not a property of the
programs — a different suite splits groups this one merges. It may therefore label a report and
must never shrink the universe a completeness claim is made over. `ARCHITECTURE.md`'s standing
rule applies exactly: an empirical grouping is not a proof, and promoting one to the other by
assertion is the failure mode this whole tool exists to refuse.

Static subsumption — structurally implied pairs, e.g. `if False and X` making every operand
mutation on `X` unreachable — is a genuine proof and a different mechanism. It is the one licensed
exception to the rule above: it is a property of the program, not of a suite, so it may shrink the
obligation universe. It lives beside the empirical half: :func:`subsumption_reason` is the pure
decision (converged by Detective), and :func:`static_subsumption` is the AST shell around it.
"""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .engine import Mutant


def redundancy_groups(kill_matrix: dict[str, list[str]]) -> list[list[str]]:
    """Mutants the CURRENT suite cannot tell apart, grouped; each group is one obligation.

    Two mutants killed by exactly the same set of tests are indistinguishable BY THIS SUITE:
    every test that detects one detects the other, so reporting both asks the reader to consider
    a distinction the evidence does not contain. `len(result)` is the number of distinct
    obligations the matrix actually witnesses.

    AN EMPTY KILLER SET IS EXCLUDED, and this is the load-bearing detail. Every unkilled mutant
    shares the empty set, so a naive grouping merges all 40 survivors into ONE — precisely
    inverting the answer, since an empty set means "no test detected this" and not "these behave
    the same". Absence of evidence groups nothing. Survivors are exactly the mutants a reader
    most needs enumerated, so they are omitted here rather than silently collapsed; the caller
    still holds them and reports them as the individual gaps they are.

    Killer lists are normalised to sets: the matrix records a killer per kill event, so order and
    repetition are artefacts of evaluation order, not distinctions. Groups and their members are
    sorted so a report is stable across runs — an unstable ordering makes two identical
    measurements produce a diff.
    """
    by_killers: dict[frozenset[str], list[str]] = {}
    for mutant, killers in kill_matrix.items():
        key = frozenset(killers)
        if not key:
            continue
        by_killers.setdefault(key, []).append(mutant)
    return sorted((sorted(group) for group in by_killers.values()), key=lambda g: g[0])


def distinct_obligations(
    kill_matrix: dict[str, list[str]],
    survivor_ids: set[str],
    static_subsumed: set[str],
) -> int:
    """The honest count of distinct things a reader must act on, over the obligation universe.

    Groups of indistinguishable killed mutants collapse to one apiece; survivors each stay their
    own, for the reason :func:`redundancy_groups` excludes them. ``kill_matrix`` is keyed by mutant
    id, and ``survivor_ids`` is the set of surviving mutant ids. A statically subsumed mutant is not
    an obligation, killed or surviving, so it is excluded from both sides by set difference: the
    killed ones leave the groups and the surviving ones leave the count. A subsumed mutant the suite
    never reached is in neither set, so the count cannot go negative. The count is derived from the
    groups rather than recomputed beside them.
    """
    live = {
        mid: killers
        for mid, killers in kill_matrix.items()
        if mid not in static_subsumed
    }
    return len(redundancy_groups(live)) + len(survivor_ids - static_subsumed)


def subsumption_reason(
    has_site: bool, in_dead_region: bool, in_short_circuit: bool, dominated: bool
) -> str:
    """The named structural reason a mutant creates no independent distinction, or ``""``.

    A pure decision over four booleans, so it is pinned by a converged suite. The order below is
    the order the reasons are decided, not a ranking of their strength. A mutant with no AST site
    cannot be proven subsumed, whatever else is true. A site in a dead region is reported as dead
    before it is reported as short-circuited, and ``dominated`` is consulted last. ``""`` is the
    one code that means the mutant stays an obligation.
    """
    if not has_site:
        return "no_ast_site"
    if in_dead_region:
        return "dead_region"
    if in_short_circuit:
        return "short_circuit_operand"
    if dominated:
        return "same_site_dominated"
    return ""


#: The reasons :func:`static_subsumption` marks a mutant with. ``no_ast_site`` and ``""`` never mark.
_SUBSUMING_REASONS = ("dead_region", "short_circuit_operand", "same_site_dominated")

#: The reason a mutant whose tree is identical to the original is subsumed under. The shell decides
#: it, not the core: such a mutant is the original, so it creates no distinction at all.
_IDENTICAL_TO_ORIGINAL = "identical_to_original"

#: Nodes the interpreter shares across one tree (a single ``ast.Add`` object serves every ``+``), so
#: they cannot be located by identity. A change to one is located at its nearest enclosing node.
_SINGLETON_NODES = (ast.operator, ast.unaryop, ast.boolop, ast.cmpop, ast.expr_context)

_JUMPS = (ast.Return, ast.Raise, ast.Continue, ast.Break)
_STATEMENT_FIELDS = ("body", "orelse", "finalbody")


def _constant_truth(test: ast.AST) -> bool | None:
    """The truth value of a literal test (an ``ast.Constant``), or ``None`` for any other test."""
    if isinstance(test, ast.Constant):
        return bool(test.value)
    return None


def _short_circuit_value(op: ast.boolop) -> bool:
    """The operand value that short-circuits a boolean operation: False for ``and``, True for ``or``."""
    return isinstance(op, ast.Or)


def _forced_truth(test: ast.AST) -> bool | None:
    """The truth value a branch test is forced to, or ``None`` when nothing settles it.

    A literal test is forced by its own truthiness. A boolean operation is forced by a LEADING literal
    that short-circuits it: ``False and x`` is always false and ``True or x`` is always true. Constancy
    deeper in the operands is not looked for, so ``x and False`` stays unforced.
    """
    if isinstance(test, ast.Constant):
        return bool(test.value)
    if isinstance(test, ast.BoolOp):
        head = _constant_truth(test.values[0])
        if head is _short_circuit_value(test.op):
            return head
    return None


def _ids_under(roots: list[ast.AST]) -> set[int]:
    """The ids of every non-singleton node under the roots, the roots included."""
    return {
        id(node)
        for root in roots
        for node in ast.walk(root)
        if not isinstance(node, _SINGLETON_NODES)
    }


class _StructuralRegions:
    """Where one function's code can never run, or is never evaluated, by a structural fact.

    ``dead`` holds the ids of nodes in a statically dead region: the untaken branch of an ``if`` or
    ``while`` whose test is forced (see :func:`_forced_truth`), and the statements after an
    unconditional jump in the same block. ``short`` holds the ids of nodes in an operand that is
    never evaluated: every value of an ``and``/``or`` after the first literal that short-circuits
    it, and the untaken arm of a ternary whose test is forced. ``dead_from`` maps
    ``(id(owner), field)`` to the index from which that statement list is dead; a list whose branch
    is untaken is dead from index 0.
    """

    def __init__(self, root: ast.AST) -> None:
        dead_roots: list[ast.AST] = []
        short_roots: list[ast.AST] = []
        self.dead_from: dict[tuple[int, str], int] = {}
        for owner in ast.walk(root):
            if isinstance(owner, (ast.If, ast.While)):
                truth = _forced_truth(owner.test)
                if truth is not None:
                    untaken = "body" if not truth else "orelse"
                    dead_roots.extend(getattr(owner, untaken))
                    self.dead_from[(id(owner), untaken)] = 0
            elif isinstance(owner, ast.IfExp):
                truth = _forced_truth(owner.test)
                if truth is not None:
                    short_roots.append(owner.orelse if truth else owner.body)
            elif isinstance(owner, ast.BoolOp):
                # Everything after the first operand that short-circuits the operation is never
                # evaluated, whatever the operands before it do at run time.
                short_on = _short_circuit_value(owner.op)
                for index, operand in enumerate(owner.values):
                    if _constant_truth(operand) is short_on:
                        short_roots.extend(owner.values[index + 1 :])
                        break
            for field in _STATEMENT_FIELDS:
                statements = getattr(owner, field, None)
                if not isinstance(statements, list):
                    continue
                jump = next(
                    (
                        i
                        for i, stmt in enumerate(statements)
                        if isinstance(stmt, _JUMPS)
                    ),
                    None,
                )
                if jump is not None:
                    dead_roots.extend(statements[jump + 1 :])
                    key = (id(owner), field)
                    self.dead_from[key] = min(
                        self.dead_from.get(key, jump + 1), jump + 1
                    )
        self.dead = _ids_under(dead_roots)
        self.short = _ids_under(short_roots)

    def position_dead(self, owner: ast.AST, field: str, index: int) -> bool:
        """Whether a position in a statement list (where a statement would sit) is dead."""
        if id(owner) in self.dead:
            return True
        start = self.dead_from.get((id(owner), field))
        return start is not None and index >= start

    def site_dead(self, site: tuple) -> bool:
        """Whether one changed location lies in a statically dead region."""
        if site[0] == "position":
            _, owner, field, index = site
            return self.position_dead(owner, field, index)
        return id(site[1]) in self.dead

    def site_short(self, site: tuple) -> bool:
        """Whether one changed location lies in an operand that is never evaluated."""
        return id(site[1]) in self.short


def _same(x: object, y: object) -> bool:
    """Structural equality for AST values; type and value for everything else.

    The type is part of the comparison: ``True`` and ``1`` are equal in Python, but they are different
    constants in the tree, and a mutation can change one into the other.
    """
    if isinstance(x, ast.AST) and isinstance(y, ast.AST):
        return ast.dump(x) == ast.dump(y)
    return type(x) is type(y) and (x is y or x == y)


def _first_divergence(before: list, after: list) -> int:
    """The index where two statement lists first differ, or the shorter length if none does."""
    for index, (x, y) in enumerate(zip(before, after, strict=False)):
        if not _same(x, y):
            return index
    return min(len(before), len(after))


def _diff_value(x: object, y: object, owner: ast.AST, sites: list[tuple]) -> None:
    """Record the changed locations between two values of one field of ``owner``."""
    if isinstance(x, ast.AST) and isinstance(y, ast.AST):
        _diff_node(x, y, owner, sites)
    elif isinstance(x, ast.AST) or isinstance(y, ast.AST) or not _same(x, y):
        sites.append(("node", owner))


def _diff_node(
    a: ast.AST, b: ast.AST, owner: ast.AST | None, sites: list[tuple]
) -> None:
    """Walk an original node beside its mutated counterpart and record every changed location.

    ``owner`` is the nearest non-singleton ancestor of ``a`` in the original tree. A change to a
    singleton is located there, since the singleton itself is shared across the tree.
    """
    if type(a) is not type(b):
        sites.append(("node", owner if isinstance(a, _SINGLETON_NODES) else a))
        return
    for field in a._fields:
        before = getattr(a, field, None)
        after = getattr(b, field, None)
        if isinstance(before, list) and isinstance(after, list):
            if len(before) != len(after):
                sites.append(("position", a, field, _first_divergence(before, after)))
                continue
            for x, y in zip(before, after, strict=True):
                _diff_value(x, y, a, sites)
        else:
            _diff_value(before, after, a, sites)


def _changed_sites(original: ast.AST, mutated: ast.AST) -> list[tuple]:
    """The changed locations of one mutant, found by walking its tree beside the original's."""
    sites: list[tuple] = []
    _diff_node(original, mutated, None, sites)
    return sites


def _dominated_ids(mutants: list[Mutant]) -> set[str]:
    """The mutants that repeat another mutant's distinction, so the first id of each group is kept.

    A content digest is the hash of the mutated function (``engine._content_mutant_id``), so two
    mutants with the same digest make the same change. They are grouped only within one polarity:
    a positive and a negative distinction are different obligations even when the code is the same.
    """
    groups: dict[tuple[str, str], set[str]] = {}
    for mutant in mutants:
        digest = mutant.mutant_id.partition("_")[2]
        groups.setdefault((digest, mutant.polarity), set()).add(mutant.mutant_id)
    dominated: set[str] = set()
    for ids in groups.values():
        dominated |= ids - {min(ids)}
    return dominated


def static_subsumption(node: ast.AST, mutants: Iterable[Mutant]) -> dict[str, str]:
    """Each statically subsumed mutant's id, mapped to the structural reason it is subsumed.

    Decided from the function's AST and each mutant's own change, never from a kill matrix: the
    structure is settled before anything runs. A mutant is subsumed when every node it changes sits
    in a statically dead region or in a short-circuited operand. It reads as a dead region when any
    of its changed nodes is dead. A mutant whose tree is identical to the original is subsumed as
    ``identical_to_original``: it is the original, so it creates no distinction at all. A mutant with
    no AST site (a Form-B wrapper marker) is never subsumed, because nothing in the AST proves it
    creates no distinction. A mutant that repeats another's distinction (same digest and polarity) is
    dominated, and the first id of each group is kept.
    """
    mutants = list(mutants)
    regions = _StructuralRegions(node)
    dominated = _dominated_ids(mutants)
    marked: dict[str, str] = {}
    for mutant in mutants:
        has_site = mutant.wrapper_factory is None
        sites = _changed_sites(node, mutant.mutated_node) if has_site else []
        if has_site and not sites:
            marked[mutant.mutant_id] = _IDENTICAL_TO_ORIGINAL
            continue
        covered = bool(sites) and all(
            regions.site_dead(site) or regions.site_short(site) for site in sites
        )
        any_dead = any(regions.site_dead(site) for site in sites)
        reason = subsumption_reason(
            has_site, covered and any_dead, covered, mutant.mutant_id in dominated
        )
        if reason in _SUBSUMING_REASONS:
            marked[mutant.mutant_id] = reason
    return marked
